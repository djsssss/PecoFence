//! 图标模式: a fence that rests as one desktop-shortcut tile.
//!
//! While open, an icon-mode fence is an ordinary fence (grid, tabs, rules, menus). Put away, it
//! is a square tile of desktop-shortcut size: the first four items as a 2×2 preview, the item
//! count as a corner badge and the fence name under it. One click opens it; a click outside it,
//! Escape, or the chevron puts it away again. Its state is the fence's `rolled_up` (saved), so a
//! restart brings the tiles back the way they were left.
//!
//! The tile is drawn by `FenceChrome::draw_icon_tile`; this module lays it out and holds the
//! state the window needs beyond the shared roll-up (the press watch that closes a clicked-open
//! tile, and the tile's own pressed / hover look).

use super::*;

/// Top padding above the square tile so the luminous rim and hover 1.045× scale never clip.
pub(super) const TILE_TOP_PAD_DIP: f32 = 4.0;
/// Gap between the tile bottom and the label line.
pub(super) const TILE_LABEL_GAP_DIP: f32 = 5.0;
/// Side of the square tile in DIPs: the size of a desktop shortcut's icon (48 DIP at 100 %), plus
/// the tile's own padding. A 64 DIP square reads as one shortcut icon.
pub(super) const TILE_DIP: f32 = 64.0;
/// Room for the fence name under the tile (DIPs): one line of 12 DIP text and its bottom shadow.
pub(super) const LABEL_DIP: f32 = 19.0;
/// Total height of the tile window in DIPs.
pub(super) const TILE_H_DIP: f32 = TILE_TOP_PAD_DIP + TILE_DIP + TILE_LABEL_GAP_DIP + LABEL_DIP;
/// Width of a tile window in DIPs: the tile plus a little breathing room on either side, so the
/// name can be longer than the tile before it is cut with an ellipsis.
pub(super) const TILE_W_DIP: f32 = 96.0;
/// Side of one preview icon in the 2×2 grid (DIPs), and the gap between them.
pub(super) const PREVIEW_ICON_DIP: f32 = 24.0;
pub(super) const PREVIEW_GAP_DIP: f32 = 4.0;
/// Corner radius of the tile (DIPs).
pub(super) const TILE_RADIUS_DIP: f32 = 16.0;
/// Height of the count badge (DIPs) and its side padding.
pub(super) const BADGE_H_DIP: f32 = 18.0;
pub(super) const BADGE_PAD_DIP: f32 = 5.0;
/// Snappy expand / collapse timings for icon-mode tiles (much faster than the standard 333 ms
/// Expander open so clicking a desktop tile feels immediate and smooth).
pub(super) const TILE_OPEN_DUR: std::time::Duration = std::time::Duration::from_millis(175);
pub(super) const TILE_CLOSE_DUR: std::time::Duration = std::time::Duration::from_millis(135);
/// Content fades in from a visible start opacity so icons appear on the very first frame.
pub(super) const TILE_OPEN_CONTENT_OPACITY: f32 = 0.35;
pub(super) const TILE_CLOSE_FADE_DUR: std::time::Duration = std::time::Duration::from_millis(60);
/// The tile's own light / dark body: a blue gradient square that reads as an app group's folder,
/// followed by the flat plate the badge and label sit on.
pub(super) const TILE_TOP: ColorF = ColorF { r: 0.45, g: 0.65, b: 0.99, a: 1.0 };
pub(super) const TILE_BOTTOM: ColorF = ColorF { r: 0.17, g: 0.37, b: 0.88, a: 1.0 };

impl FenceViewState {
    /// The window is an icon-mode fence resting as a tile: its saved state is rolled up and it is
    /// not hover-peeking, rolling, or expanded for a search.
    pub(super) fn as_tile(&self) -> bool {
        self.icon_mode && self.rolled_at_rest() && !self.search_expanded && !self.retired
    }

    /// The window is an icon-mode fence that is open (or opening): the ordinary fence look.
    pub(super) fn icon_mode_open(&self) -> bool {
        self.icon_mode && !self.roll_target() && !self.peeking
    }

    /// Side of the square tile in DIPs (user-tunable in Settings › 图标模式外观).
    pub(super) fn tile_side_dip(&self) -> f32 {
        self.behavior.icon_tile.get().clamped().size
    }

    /// Total width of the tile window in DIPs (keeps breathing room for labels and badge overhang).
    pub(super) fn tile_w_dip(&self) -> f32 {
        (self.tile_side_dip() + 28.0).max(80.0)
    }

    /// Total height of the tile window in DIPs.
    pub(super) fn tile_h_dip(&self) -> f32 {
        TILE_TOP_PAD_DIP + self.tile_side_dip() + TILE_LABEL_GAP_DIP + LABEL_DIP
    }

    /// Height of the tile window (device px): top pad + tile square + gap + label line.
    pub(super) fn tile_h_px(&self) -> i32 {
        (self.tile_h_dip() * self.scale()).round() as i32
    }

    /// Width of the tile window (device px).
    pub(super) fn tile_w_px(&self) -> i32 {
        (self.tile_w_dip() * self.scale()).round() as i32
    }

    /// Where the tile sits inside the window (DIPs): centred horizontally, with top breathing room.
    pub(super) fn tile_rect(&self, w: f32, h: f32) -> Rect {
        let side = self
            .tile_side_dip()
            .min(w)
            .min((h - TILE_TOP_PAD_DIP).max(0.0));
        Rect::from_xywh((w - side) / 2.0, TILE_TOP_PAD_DIP, side, side)
    }

    /// The badge's text: how many items the shown fence holds (a tab's or the host's own).
    pub(super) fn tile_count(&self) -> usize {
        self.items.len()
    }

    /// 图标模式: a mouse button went down at `pt` (screen) while the fence is open. A press that
    /// lands outside it (and not on the taskbar) puts it back into its tile. Returns whether it
    /// did.
    pub(super) fn tile_press_at(&mut self, hwnd: HWND, pt: pecofence_platform::POINT) -> bool {
        if self.tile_press.is_none() || !self.icon_mode || self.roll_target() || self.peeking {
            return false;
        }
        let r = window::window_rect(hwnd);
        if pt.x >= r.left && pt.x < r.right && pt.y >= r.top && pt.y < r.bottom {
            return false;
        }
        // The taskbar and the other shell bands are not the desktop; the desktop of any monitor
        // is.
        if let Some(mon) = monitors::query(monitors::monitor_from_point(pt.x, pt.y)) {
            let w = mon.work_area;
            if pt.y < w.top || pt.y >= w.bottom || pt.x < w.left || pt.x >= w.right {
                return false;
            }
        }
        self.peeking = false;
        self.start_roll_anim(true);
        true
    }
}
