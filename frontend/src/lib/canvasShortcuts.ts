export const creationKeys = { text: 'T', image: 'I', audio: 'S', video: 'V' } as const;
export function creationModality(key: string) {
  return (Object.keys(creationKeys) as (keyof typeof creationKeys)[]).find(
    (kind) => creationKeys[kind] === key.toUpperCase(),
  );
}

export function shortcut(
  text: string,
  platform = typeof navigator === 'undefined' ? '' : navigator.platform,
) {
  return text.replace(/(?:Cmd\/)?Ctrl/g, /Mac|iPhone|iPad/i.test(platform) ? '⌘' : 'Ctrl');
}
