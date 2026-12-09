import { type FormEvent, useId, useState } from 'react';
import { ArrowLeft, Check, Eye, EyeOff, Sparkles } from 'lucide-react';
import { LumenLogo } from '@/components/common/LumenLogo';
import { Button, Input, SegmentedControl } from '@/components/ui';
import { fetchProviderSettingsApi, loginUser, registerUser } from '@/lib/api';
import { continuePromptIntoCanvas } from '@/lib/continueToCanvas';
import { useI18n } from '@/lib/i18n';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const ALPHANUMERIC_RE = /^[A-Za-z0-9]+$/;

export function AuthPage() {
  const authMode = useAuthStore((s) => s.authMode);
  const setAuthMode = useAuthStore((s) => s.setAuthMode);
  const pendingIntent = useAuthStore((s) => s.pendingIntent);
  const setPendingIntent = useAuthStore((s) => s.setPendingIntent);
  const consumePendingIntent = useAuthStore((s) => s.consumePendingIntent);
  const setSession = useAuthStore((s) => s.setSession);

  const enterAuth = useCanvasStore((s) => s.enterAuth);
  const enterWorkspace = useCanvasStore((s) => s.enterWorkspace);
  const enterSharedCanvas = useCanvasStore((s) => s.enterSharedCanvas);
  const openCanvasInWorkspace = useCanvasStore((s) => s.openCanvasInWorkspace);
  const createAndOpenCanvas = useCanvasStore((s) => s.createAndOpenCanvas);
  const goHome = useCanvasStore((s) => s.goHome);

  const resolvedTheme = usePreferencesStore((s) => s.resolvedTheme);
  const { t } = useI18n();
  const isDark = resolvedTheme === 'dark';

  const [nickname, setNickname] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [email, setEmail] = useState('');
  const [phone, setPhone] = useState('');

  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const idPrefix = useId();
  const nicknameId = `${idPrefix}-nickname`;
  const usernameId = `${idPrefix}-username`;
  const passwordId = `${idPrefix}-password`;
  const emailId = `${idPrefix}-email`;
  const phoneId = `${idPrefix}-phone`;

  const handleBackHome = () => {
    setPendingIntent(null);
    goHome();
  };

  const hasSpecialChars =
    authMode === 'register' && username.length > 0 && !ALPHANUMERIC_RE.test(username);

  const switchMode = (nextMode: 'login' | 'register') => {
    setErrorMsg(null);
    setAuthMode(nextMode);
    enterAuth(nextMode);
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setErrorMsg(null);

    const trimmedUsername = username.trim();
    if (authMode === 'register') {
      if (!nickname.trim()) {
        setErrorMsg(t.auth.errNicknameRequired);
        return;
      }
      if (!ALPHANUMERIC_RE.test(trimmedUsername)) {
        setErrorMsg(t.auth.errUsernameInvalid);
        return;
      }
    }

    setSubmitting(true);
    let authRes: Awaited<ReturnType<typeof loginUser>>;
    try {
      authRes =
        authMode === 'register'
          ? await registerUser({
              nickname: nickname.trim(),
              username: trimmedUsername,
              password,
              email,
              phone,
            })
          : await loginUser(trimmedUsername, password);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : t.auth.errFallback);
      setSubmitting(false);
      return;
    }

    setSession(authRes.access_token, authRes.user);

    // Seamlessly resume user's pending operation across all 5 post-auth branches
    try {
      const intent = consumePendingIntent();
      if (intent?.type === 'submit_prompt') {
        const runPromptContinuation = async () => {
          await continuePromptIntoCanvas({
            prompt: intent.prompt,
            attachedName: intent.attachedName,
            uploadedFiles: intent.uploadedFiles,
            modelId: intent.modelId,
            modelLabel: intent.modelLabel,
            thinkingEffort: intent.thinkingEffort,
            webSearch: intent.webSearch,
          });
        };
        let deepseekEnabled = true;
        try {
          const prov = await fetchProviderSettingsApi();
          deepseekEnabled = Boolean(prov.deepseek_enabled);
          useRuntimeStore.getState().setProviderStatus({
            loaded: true,
            deepseekEnabled,
            arkEnabled: Boolean(prov.ark_enabled),
            speechEnabled: Boolean(prov.speech_enabled),
            dashscopeEnabled: Boolean(prov.dashscope_enabled),
          });
        } catch {
          deepseekEnabled = true;
        }

        if (!deepseekEnabled) {
          useRuntimeStore.getState().setPendingByokAction(async () => {
            try {
              await runPromptContinuation();
            } catch (err) {
              useRuntimeStore
                .getState()
                .showToast(
                  err instanceof Error ? err.message : t.workspace.toastCreateFailed,
                  'warning',
                );
            }
          });
          goHome();
          useRuntimeStore.getState().openSettingsModal(true, 'providers');
        } else {
          await runPromptContinuation();
        }
      } else if (intent?.type === 'open_share') {
        enterSharedCanvas(intent.canvasId);
      } else if (intent?.type === 'enter_workspace') {
        enterWorkspace();
      } else if (intent?.type === 'enter_canvas') {
        if (intent.canvasId) {
          try {
            await openCanvasInWorkspace(intent.canvasId);
          } catch {
            await createAndOpenCanvas({
              title: t.workspace.untitledCanvas,
              spaceType: 'personal',
              folderId: null,
            });
          }
        } else {
          await createAndOpenCanvas({
            title: t.workspace.untitledCanvas,
            spaceType: 'personal',
            folderId: null,
          });
        }
      } else {
        goHome();
      }
    } catch (err) {
      useRuntimeStore
        .getState()
        .showToast(
          err instanceof Error ? err.message : t.workspace.toastCreateFailed,
          'warning',
        );
      goHome();
    } finally {
      setSubmitting(false);
    }
  };

  const pendingAttachmentLabel =
    pendingIntent?.type === 'submit_prompt'
      ? pendingIntent.uploadedFiles?.[0]?.name || pendingIntent.attachedName || ''
      : '';
  const pendingPromptPreview =
    pendingIntent?.type === 'submit_prompt'
      ? pendingIntent.prompt.trim() ||
        (pendingAttachmentLabel ? `${t.auth.attachmentTag} ${pendingAttachmentLabel}` : '')
      : '';

  return (
    <div className="h-screen w-screen overflow-hidden bg-canvas text-fg lg:grid lg:grid-cols-[1.05fr_1fr]">
      {/* Left Pane: Editorial Brand & Atmospheric Prismatic Stage (lg+) */}
      <aside className="relative hidden h-full flex-col justify-between overflow-hidden border-r border-line bg-shell p-12 xl:p-16 lg:flex">
        {/* Soft Blurred Prismatic Aurora + Subtle Canvas Dot Matrix */}
        <div
          aria-hidden="true"
          style={{
            background:
              'radial-gradient(520px 380px at 22% 20%, rgba(110, 175, 254, 0.28), transparent 72%), radial-gradient(540px 420px at 78% 46%, rgba(148, 150, 253, 0.26), transparent 72%), radial-gradient(480px 380px at 36% 84%, rgba(255, 111, 120, 0.2), transparent 72%), radial-gradient(440px 340px at 84% 88%, rgba(104, 233, 195, 0.2), transparent 72%)',
          }}
          className="pointer-events-none absolute inset-0"
        />
        <div
          aria-hidden="true"
          style={{
            backgroundImage: 'radial-gradient(var(--lm-canvas-dot) 1px, transparent 1.2px)',
            backgroundSize: '22px 22px',
          }}
          className="pointer-events-none absolute inset-0 opacity-75"
        />

        {/* Top: Original Lumen Brand Lockup */}
        <div className="relative z-10">
          <button
            type="button"
            onClick={handleBackHome}
            aria-label="Lumen"
            className="inline-flex items-center transition-opacity hover:opacity-85 cursor-pointer"
          >
            <LumenLogo size={26} showWordmark tone={isDark ? 'light' : 'dark'} animateOnBoot />
          </button>
        </div>

        {/* Center: Editorial Copy & 3 Brand Capability Points */}
        <div className="relative z-10 my-auto max-w-[460px]">
          <h2 className="text-[28px] leading-[1.22] font-semibold tracking-[-0.02em] text-fg">
            {t.home.headline}
          </h2>
          <p className="mt-3 text-[15px] leading-relaxed text-fg-muted">
            {t.auth.brandTagline}
          </p>

          <ul className="mt-8 space-y-3.5">
            {t.auth.brandPoints.map((point, idx) => (
              <li key={idx} className="flex items-start gap-3">
                <span className="mt-0.5 inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-[6px] border border-line bg-panel text-accent shadow-lm-sm">
                  <Check className="h-3 w-3" strokeWidth={2} aria-hidden="true" />
                </span>
                <span className="text-[14px] leading-relaxed text-fg">{point}</span>
              </li>
            ))}
          </ul>
        </div>

        {/* Bottom: Signature Brand Spectrum Accent */}
        <div className="relative z-10 flex items-center gap-3">
          <span className="lumen-brand-bar h-[2px] w-12 rounded-[2px] opacity-85" aria-hidden="true" />
        </div>
      </aside>

      {/* Right Pane: Scrollable Form Column */}
      <div className="relative flex h-full flex-col overflow-y-auto bg-canvas">
        {/* Top Bar with Mobile Brand Lockup + Return to Home */}
        <div className="flex shrink-0 items-center justify-between px-6 pt-5 sm:px-8">
          <button
            type="button"
            onClick={handleBackHome}
            aria-label="Lumen"
            className="inline-flex items-center transition-opacity hover:opacity-85 lg:hidden cursor-pointer"
          >
            <LumenLogo size={20} showWordmark tone={isDark ? 'light' : 'dark'} />
          </button>

          <Button
            variant="ghost"
            size="sm"
            icon={<ArrowLeft className="h-3.5 w-3.5" strokeWidth={1.75} />}
            onClick={handleBackHome}
            className="ml-auto"
          >
            {t.auth.backHome}
          </Button>
        </div>

        {/* Centered Form Card */}
        <div className="m-auto flex w-full flex-col items-center px-4 py-8 sm:px-8">
          <div className="w-full max-w-[408px] rounded-[24px] border border-line-strong/75 bg-panel/92 p-8 shadow-lm-lg backdrop-blur-2xl">
            {/* Form Header */}
            <div>
              <h1 className="text-[18px] font-semibold tracking-[-0.015em] text-fg">
                {authMode === 'login' ? t.auth.loginTitle : t.auth.registerTitle}
              </h1>
              <p className="mt-1 text-[12px] text-fg-muted">
                {pendingPromptPreview ? t.auth.pendingSubtitle : t.auth.defaultSubtitle}
              </p>
            </div>

            {/* Mode Segmented Control */}
            <SegmentedControl
              fullWidth
              className="mt-5"
              value={authMode}
              onChange={switchMode}
              options={[
                { value: 'login', label: t.auth.tabLogin },
                { value: 'register', label: t.auth.tabRegister },
              ]}
            />

            {/* Pending Prompt Continuation Preview Banner */}
            {pendingIntent?.type === 'submit_prompt' && pendingPromptPreview && (
              <div className="mt-4 flex items-start gap-2.5 rounded-[8px] border border-accent/30 bg-accent-soft px-3 py-2.5 text-[12px] text-fg">
                <Sparkles
                  className="mt-0.5 h-3.5 w-3.5 shrink-0 text-accent"
                  strokeWidth={1.75}
                  aria-hidden="true"
                />
                <div className="min-w-0 flex-1">
                  <div className="font-medium text-accent">{t.auth.pendingBannerTitle}</div>
                  <div className="mt-0.5 truncate text-fg-muted">{pendingPromptPreview}</div>
                </div>
              </div>
            )}

            {/* Auth Form */}
            <form onSubmit={(e) => void handleSubmit(e)} className="mt-5 space-y-3.5">
              {authMode === 'register' && (
                <div>
                  <label
                    htmlFor={nicknameId}
                    className="mb-1.5 block text-[12px] font-medium text-fg-muted"
                  >
                    {t.auth.nickname} <span className="text-accent">*</span>
                  </label>
                  <Input
                    id={nicknameId}
                    type="text"
                    required
                    minLength={1}
                    maxLength={100}
                    value={nickname}
                    onChange={(e) => setNickname(e.target.value)}
                    placeholder={t.auth.nicknamePlaceholder}
                    className="h-9"
                  />
                </div>
              )}

              <div>
                <label
                  htmlFor={usernameId}
                  className="mb-1.5 block text-[12px] font-medium text-fg-muted"
                >
                  {t.auth.username} <span className="text-accent">*</span>
                </label>
                <Input
                  id={usernameId}
                  type="text"
                  required
                  minLength={2}
                  maxLength={64}
                  autoComplete="username"
                  invalid={hasSpecialChars}
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  placeholder={
                    authMode === 'register'
                      ? t.auth.usernameRegisterPlaceholder
                      : t.auth.usernameLoginPlaceholder
                  }
                  className="h-9"
                />
                {hasSpecialChars && (
                  <p className="mt-1 text-[12px] text-danger">{t.auth.usernameInvalidHint}</p>
                )}
              </div>

              <div>
                <label
                  htmlFor={passwordId}
                  className="mb-1.5 block text-[12px] font-medium text-fg-muted"
                >
                  {t.auth.password} <span className="text-accent">*</span>
                </label>
                <div className="relative">
                  <Input
                    id={passwordId}
                    type={showPassword ? 'text' : 'password'}
                    required
                    minLength={6}
                    autoComplete={authMode === 'register' ? 'new-password' : 'current-password'}
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    placeholder={
                      authMode === 'register'
                        ? t.auth.passwordRegisterPlaceholder
                        : t.auth.passwordLoginPlaceholder
                    }
                    className="h-9 pr-9"
                  />
                  <button
                    type="button"
                    onClick={() => setShowPassword((v) => !v)}
                    aria-label={showPassword ? t.auth.hidePassword : t.auth.showPassword}
                    className="absolute top-1/2 right-2 inline-flex h-6 w-6 -translate-y-1/2 items-center justify-center rounded-[6px] text-fg-faint transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                  >
                    {showPassword ? (
                      <EyeOff className="h-3.5 w-3.5" strokeWidth={1.75} />
                    ) : (
                      <Eye className="h-3.5 w-3.5" strokeWidth={1.75} />
                    )}
                  </button>
                </div>
              </div>

              {authMode === 'register' && (
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div>
                    <label
                      htmlFor={emailId}
                      className="mb-1.5 flex items-center justify-between text-[12px] font-medium text-fg-muted"
                    >
                      <span>{t.auth.email}</span>
                      <span className="text-[11px] font-normal text-fg-faint">
                        {t.auth.optional}
                      </span>
                    </label>
                    <Input
                      id={emailId}
                      type="email"
                      autoComplete="email"
                      value={email}
                      onChange={(e) => setEmail(e.target.value)}
                      placeholder="name@example.com"
                      className="h-9"
                    />
                  </div>

                  <div>
                    <label
                      htmlFor={phoneId}
                      className="mb-1.5 flex items-center justify-between text-[12px] font-medium text-fg-muted"
                    >
                      <span>{t.auth.phone}</span>
                      <span className="text-[11px] font-normal text-fg-faint">
                        {t.auth.optional}
                      </span>
                    </label>
                    <Input
                      id={phoneId}
                      type="tel"
                      autoComplete="tel"
                      value={phone}
                      onChange={(e) => setPhone(e.target.value)}
                      placeholder="13800000000"
                      className="h-9"
                    />
                  </div>
                </div>
              )}

              {errorMsg && (
                <div
                  role="alert"
                  className="rounded-[8px] border border-danger/30 bg-danger/10 px-3 py-2 text-[12px] text-danger"
                >
                  {errorMsg}
                </div>
              )}

              <Button
                type="submit"
                variant="primary"
                size="lg"
                loading={submitting}
                disabled={hasSpecialChars}
                className="mt-2 w-full"
              >
                {authMode === 'login'
                  ? pendingPromptPreview
                    ? t.auth.btnLoginContinue
                    : t.auth.btnLogin
                  : pendingPromptPreview
                    ? t.auth.btnRegisterContinue
                    : t.auth.btnRegister}
              </Button>
            </form>
          </div>
        </div>
      </div>
    </div>
  );
}
