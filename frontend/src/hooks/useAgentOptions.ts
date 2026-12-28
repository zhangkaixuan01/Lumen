import { useMemo } from 'react';
import {
  AGENT_MODEL_OPTIONS,
  AGENT_THINKING_OPTIONS,
  GENERATION_MODE_OPTIONS,
  MEDIA_QUALITY_TIER_OPTIONS,
} from '@/config/agentPreferences';
import { useCopy } from '@/lib/localeText';

export function useAgentOptions() {
  const copy = useCopy();
  return useMemo(() => {
    function localize<
      T extends {
        label: string;
        labelTw: string;
        labelEn: string;
        desc: string;
        descTw: string;
        descEn: string;
        shortLabel: string;
        shortLabelTw: string;
        shortLabelEn?: string;
      },
    >(opt: T) {
      return {
        ...opt,
        label: copy(opt.label, opt.labelTw, opt.labelEn),
        shortLabel: copy(opt.shortLabel, opt.shortLabelTw, opt.shortLabelEn ?? opt.labelEn),
        desc: copy(opt.desc, opt.descTw, opt.descEn),
      };
    }
    return {
      copy,
      generationModes: GENERATION_MODE_OPTIONS.map(localize),
      qualityTiers: MEDIA_QUALITY_TIER_OPTIONS.map(localize),
      thinkingLevels: AGENT_THINKING_OPTIONS.map(localize),
      agentModels: AGENT_MODEL_OPTIONS.map((m) => ({ ...m, desc: copy(m.desc, m.descTw, m.descEn) })),
    };
  }, [copy]);
}
