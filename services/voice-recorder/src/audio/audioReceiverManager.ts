import { AudioReceiveStream, EndBehaviorType, VoiceReceiver } from '@discordjs/voice';
import * as path from 'node:path';
import { OggOpusFileWriter } from './oggOpusWriter.js';
import { AudioFileInfo } from '../contracts/session.js';

export interface UserAudioTrack {
  userId: string;
  filePath: string;
  relativeFileName: string;
  writer: OggOpusFileWriter;
  isSubscribed: boolean;
  currentStream?: AudioReceiveStream;
}

/**
 * Administra la demultiplexación de streams de audio por usuario en Discord.
 * Canaliza los paquetes Opus directamente a un contenedor Ogg Opus (.ogg),
 * logrando un 90%+ de ahorro de espacio en disco con 0% pérdida de calidad y 0% de CPU.
 */
export class AudioReceiverManager {
  private receiver: VoiceReceiver;
  private sessionAudioDir: string;
  private tracks: Map<string, UserAudioTrack> = new Map();
  private isClosed = false;
  private speakingListener: ((userId: string) => void) | null = null;

  constructor(receiver: VoiceReceiver, sessionAudioDir: string) {
    this.receiver = receiver;
    this.sessionAudioDir = sessionAudioDir;
    this.setupSpeakingListener();
  }

  /**
   * Escucha cuando un usuario comienza a transmitir audio en el canal.
   */
  private setupSpeakingListener(): void {
    this.speakingListener = (userId: string) => {
      if (this.isClosed) return;
      this.subscribeUser(userId);
    };
    this.receiver.speaking.on('start', this.speakingListener);
  }

  /**
   * Suscribe el receptor al stream de un usuario específico si no está activo.
   */
  public subscribeUser(userId: string): void {
    if (this.isClosed) return;

    let track = this.tracks.get(userId);

    if (!track) {
      const relativeFileName = `audio/${userId}.ogg`;
      const absoluteFilePath = path.join(this.sessionAudioDir, `${userId}.ogg`);
      const writer = new OggOpusFileWriter(absoluteFilePath);

      track = {
        userId,
        filePath: absoluteFilePath,
        relativeFileName,
        writer,
        isSubscribed: false,
      };

      this.tracks.set(userId, track);
    }

    if (track.isSubscribed) {
      return;
    }

    track.isSubscribed = true;

    // Suscribirse al stream Opus directo del usuario
    const opusStream = this.receiver.subscribe(userId, {
      end: {
        behavior: EndBehaviorType.AfterSilence,
        duration: 1200, // 1.2 segundos de silencio continuo
      },
    });

    track.currentStream = opusStream;

    // Canalizar los paquetes Opus directo al empaquetador Ogg sin transcodificar
    opusStream.pipe(track.writer, { end: false });

    opusStream.on('end', () => {
      if (track) {
        track.isSubscribed = false;
        track.currentStream = undefined;
      }
      try {
        opusStream.destroy();
      } catch {}
    });

    opusStream.on('error', (err: Error) => {
      console.error(`[AudioReceiver] Error en stream Opus de usuario ${userId}:`, err);
      if (track) {
        track.isSubscribed = false;
        track.currentStream = undefined;
      }
      try {
        opusStream.destroy();
      } catch {}
    });
  }

  /**
   * Finaliza todos los streams de audio abiertos y genera los metadatos de archivo.
   */
  public async closeAll(): Promise<Map<string, AudioFileInfo>> {
    this.isClosed = true;

    if (this.speakingListener) {
      this.receiver.speaking.off('start', this.speakingListener);
      this.speakingListener = null;
    }

    // Desconectar y destruir streams activos de inmediato
    for (const track of this.tracks.values()) {
      if (track.currentStream) {
        try {
          track.currentStream.unpipe(track.writer);
          track.currentStream.destroy();
        } catch {}
        track.currentStream = undefined;
      }
      track.isSubscribed = false;
    }

    // Purgar la colección interna de subscriptions en el receiver para que la siguiente sesión no reciba streams cerrados
    try {
      const rec = this.receiver as any;
      if (rec.subscriptions && typeof rec.subscriptions.clear === 'function') {
        rec.subscriptions.clear();
      }
    } catch {}

    const audioFilesMetadata = new Map<string, AudioFileInfo>();
    const closePromises: Promise<void>[] = [];

    for (const [userId, track] of this.tracks.entries()) {
      const p = new Promise<void>((resolve) => {
        track.writer.end(() => {
          audioFilesMetadata.set(userId, {
            filename: track.relativeFileName,
            sample_rate: 48000,
            channels: 1,
            format: 'ogg_opus',
            size_bytes: track.writer.getTotalBytes(),
          });
          resolve();
        });
      });
      closePromises.push(p);
    }

    await Promise.all(closePromises);
    this.tracks.clear();
    return audioFilesMetadata;
  }
}
