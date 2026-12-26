import { AudioLines, Languages, Music, Split, Volume2 } from 'lucide-react';
import type { AudioPurpose } from './catalog';
import { AUDIO_PURPOSES } from './options';

const icons: Record<AudioPurpose, typeof Music> = {
  music: Music,
  voice: Volume2,
  sfx: AudioLines,
  separate: Split,
  dubbing: Languages,
};

export const AUDIO_PURPOSE_OPTIONS = AUDIO_PURPOSES.map(option => ({
  ...option,
  Icon: icons[option.id],
}));
