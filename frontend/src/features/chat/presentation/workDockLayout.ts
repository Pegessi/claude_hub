/**
 * Geometry helpers for ChatUnifiedWorkDock's wide-screen rail and desktop
 * popover. Keeping the pixel bounds pure lets unit tests verify that neither
 * reveal overlaps the centered 860px chat/composer column horizontally or
 * crosses the bottom efficiency banner / Goal bar / inbox / composer stack
 * vertically.
 */

/** Centered chat & composer column (860px) plus horizontal breathing padding. */
export const CHAT_COLUMN_PX = 900
export const RAIL_MIN_PX = 230
export const RAIL_MAX_PX = 300
/** Pane right inset (8px, aligned with .pane-chrome) + 16px column gap. */
export const RAIL_GUTTER_INSET_PX = 24
/** .pane-chrome top (6px) + height (24px) + 8px gap below chrome. */
export const RAIL_TOP_PX = 38
export const RAIL_BOTTOM_GAP_PX = 12
export const RAIL_MAX_HEIGHT_PX = 560
/** Below one row of vertical room, hide the passive rail rather than clipping. */
export const RAIL_MIN_VISIBLE_HEIGHT_PX = 48

/** .pane-chrome top (6px) + height (24px) + 6px gap below chrome. */
export const POPOVER_TOP_PX = 36
export const POPOVER_BOTTOM_GAP_PX = 12
export const POPOVER_MAX_WIDTH_PX = 376
export const POPOVER_MIN_WIDTH_PX = 160
export const POPOVER_MAX_HEIGHT_PX = 440
export const POPOVER_MIN_HEIGHT_PX = 72

/** Conservative fallback while .structured-timeline has not been measured yet
 *  (covers a typical single-line composer ~104px + efficiency banner ~32px). */
export const DEFAULT_BOTTOM_INSET_PX = 136

export function computeRailWidth(gutter: number): number {
  return Math.min(RAIL_MAX_PX, Math.floor(gutter))
}

export function computeRailMaxHeight(
  paneHeight: number,
  bottomInset: number | null,
): number | null {
  if (paneHeight <= 0) return null
  const inset = Math.max(0, bottomInset ?? DEFAULT_BOTTOM_INSET_PX)
  const viewportCap = Math.floor(paneHeight * 0.7)
  const safeAboveBottom = paneHeight - RAIL_TOP_PX - inset - RAIL_BOTTOM_GAP_PX
  return Math.max(0, Math.min(RAIL_MAX_HEIGHT_PX, viewportCap, safeAboveBottom))
}

export function computePopoverMaxWidth(paneWidth: number): number | null {
  if (paneWidth <= 0) return null
  return Math.max(POPOVER_MIN_WIDTH_PX, Math.min(POPOVER_MAX_WIDTH_PX, paneWidth - 16))
}

export function computePopoverMaxHeight(
  paneHeight: number,
  bottomInset: number | null,
): number | null {
  if (paneHeight <= 0) return null
  const inset = Math.max(0, bottomInset ?? DEFAULT_BOTTOM_INSET_PX)
  const paneLimit = Math.max(0, paneHeight - POPOVER_TOP_PX - POPOVER_BOTTOM_GAP_PX)
  const safeAboveBottom = paneHeight - POPOVER_TOP_PX - inset - POPOVER_BOTTOM_GAP_PX
  return Math.min(
    POPOVER_MAX_HEIGHT_PX,
    paneLimit,
    Math.max(POPOVER_MIN_HEIGHT_PX, safeAboveBottom),
  )
}
