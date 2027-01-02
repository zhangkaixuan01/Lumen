// HTML maxlength counts UTF-16 units and silently truncates pasted passwords.
// The API counts Unicode code points. Never normalize or trim submitted values.
export function passwordLength(value: string) {
  return Array.from(value).length;
}

export const MAX_PASSWORD_LENGTH = 128;
export const MIN_NEW_PASSWORD_LENGTH = 6;
