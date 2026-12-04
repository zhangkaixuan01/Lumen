/**
 * Centralized z-index ladder across Lumen surfaces.
 * Never scatter ad-hoc z-[xxx] magic numbers in components.
 */
export const LAYERS = {
  /** Canvas persistent chrome: top bar, creation rail, zoom/status bar, minimap */
  CANVAS_CHROME: 20,
  /** Bottom command dock, multi-select bar, spotlight banners, collaborator cursors */
  CANVAS_FLOATING: 30,
  /** Circle-to-Agent annotation layer & collapsed top-left breadcrumb */
  CANVAS_ANNOTATE: 35,
  /** Docked sidebars, asset library drawer, blank-canvas context menu */
  DOCK_DRAWER: 40,
  /** Inline composer menus (@mention, /slash, parameter dropdowns, ref-pick header) */
  INLINE_POPOVER: 50,
  /** Stage-docked review comments drawer */
  COMMENTS_DRAWER: 75,
  /** Standard dialogs (Search, Shortcuts, Share, Save Template, Storyboard Rough-Cut) */
  MODAL: 85,
  /** Portal context menus (Node right-click, Sidebar item menu, Tooltip) */
  CONTEXT_PORTAL: 90,
  /** Creative Labs & Fullscreen Media Loupe */
  STUDIO: 95,
  /** Fullscreen Rich Markdown Script Editor */
  SCRIPT_STUDIO: 100,
  /** Character Casting Dossier Modal */
  CHARACTER_MODAL: 108,
  /** Settings Dialog, Memory Popover & Context Meter */
  SETTINGS: 110,
  /** Team create/rename & Account popover */
  ACCOUNT_POPOVER: 120,
  /** Team Members & Team management dialogs */
  TEAM_MODAL: 122,
  /** Notification Inbox Popover */
  NOTIFICATION_POPOVER: 125,
  /** Secondary destructive confirmation dialogs */
  CONFIRM_DIALOG: 130,
  /** Edit permission request dialog (may open above read-only overlays) */
  PERMISSION_MODAL: 135,
  /** Topmost global Toast stack */
  TOAST: 150,
} as const;
