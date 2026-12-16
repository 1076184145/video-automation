// Central SVG icon registry.
//
// Every icon is a 24x24 line drawing in `currentColor`, so it inherits its
// color from the surrounding text (nav links, buttons, badges). The stroke is
// 1.5px at any rendered size (style.css sets `vector-effect: non-scaling-stroke`
// on `svg.line-icon path`); render icons at 14px or 16px. Views call
// `icon(name)` instead of hardcoding SVG markup or using glyphs as chrome.
//
// The returned strings are trusted, static markup — never build them from
// user input.

const LINE_ICONS = {
  // Navigation
  home: "M4 10.5 12 4l8 6.5V20a1 1 0 0 1-1 1h-5v-6h-4v6H5a1 1 0 0 1-1-1v-9.5Z",
  new: "M12 5v14M5 12h14",
  library: "M5 4h3v16H5zM10 4h3v16h-3zM15.2 4.6l2.9-.8 3.9 15.5-2.9.8z",
  settings: "M20.7 10.6 L20.7 13.4 L18.5 13.6 L17.7 15.5 L19.2 17.1 L17.1 19.2 L15.5 17.7 L13.6 18.5 L13.4 20.7 L10.6 20.7 L10.4 18.5 L8.5 17.7 L6.9 19.2 L4.8 17.1 L6.3 15.5 L5.5 13.6 L3.3 13.4 L3.3 10.6 L5.5 10.4 L6.3 8.5 L4.8 6.9 L6.9 4.8 L8.5 6.3 L10.4 5.5 L10.6 3.3 L13.4 3.3 L13.6 5.5 L15.5 6.3 L17.1 4.8 L19.2 6.9 L17.7 8.5 L18.5 10.4ZM9.4 12a2.6 2.6 0 1 0 5.2 0a2.6 2.6 0 1 0-5.2 0",
  director: "M4 7h11v10H4zM15 10.5l5-3v9l-5-3M7 4.5h5",
  dashboard: "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z",
  projects: "M3 6.5A1.5 1.5 0 0 1 4.5 5H9l2 2.5h8.5A1.5 1.5 0 0 1 21 9v9.5a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 18.5z",
  publish: "M12 15V4m-4.5 4.5L12 4l4.5 4.5M4 14v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4",
  // Activity dock
  queue: "M4 6h16M4 12h16M4 18h10",
  log: "M6 3h9l4 4v14H6zM14 3v5h5M9 12h7M9 16h7",
  // Direction
  chevron_up: "m6 15 6-6 6 6",
  chevron_down: "m6 9 6 6 6-6",
  chevron_right: "m9 6 6 6-6 6",
  arrow_right: "M5 12h14m-5-5 5 5-5 5",
  arrow_up: "M12 19V5m-5 5 5-5 5 5",
  arrow_down: "M12 5v14m-5-5 5 5 5-5",
  external: "M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5",
  // State
  check: "m5 12.5 4.5 4.5L19 7.5",
  exclaim: "M12 5.5v8M12 18v.5",
  alert: "M12 4 2.5 20h19L12 4ZM12 10v4.5M12 17.2v.3",
  info: "M3.5 12a8.5 8.5 0 1 0 17 0a8.5 8.5 0 1 0-17 0M12 11v5.5M12 7.8v.2",
  lock: "M7 11V8a5 5 0 0 1 10 0v3M5.5 11h13v9.5h-13z",
  x: "M6.5 6.5l11 11M17.5 6.5l-11 11",
  // Theme
  sun: "M8 12a4 4 0 1 0 8 0a4 4 0 1 0-8 0M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4",
  moon: "M19.5 14.5A7.5 7.5 0 0 1 9.5 4.5a7.5 7.5 0 1 0 10 10Z",
  monitor: "M3.5 5h17v11h-17zM9 20h6M12 16v4",
  // Views and objects
  search: "M5 11a6 6 0 1 0 12 0a6 6 0 1 0-12 0M15.5 15.5 20 20",
  trash: "M4 7h16M9.5 7V4.5h5V7M6.5 7l1 13h9l1-13M10 11v5.5M14 11v5.5",
  list: "M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01",
  board: "M4 4h5v16H4zM10.5 4h5v10h-5zM17 4h3v7h-3z",
  download: "M12 4v11m-4.5-4.5L12 15l4.5-4.5M5 20h14",
  upload: "M12 20V9m-4.5 4.5L12 9l4.5 4.5M5 4h14",
  copy: "M9 9h11v11H9zM5 15H4V4h11v1",
  folder: "M3 6.5A1.5 1.5 0 0 1 4.5 5H9l2 2.5h8.5A1.5 1.5 0 0 1 21 9v9.5a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 18.5z",
  phone: "M8 3h8a1.5 1.5 0 0 1 1.5 1.5v15A1.5 1.5 0 0 1 16 21H8a1.5 1.5 0 0 1-1.5-1.5v-15A1.5 1.5 0 0 1 8 3ZM11 18h2",
  film: "M4 5h16v14H4zM8 5v14M16 5v14M4 9.5h4M4 14.5h4M16 9.5h4M16 14.5h4",
  play: "M8 5.5v13l10.5-6.5z",
  sparkle: "M12 3.5 13.8 9 19.5 12 13.8 15 12 20.5 10.2 15 4.5 12 10.2 9z",
  record: "M9 12a3 3 0 1 0 6 0a3 3 0 1 0-6 0M3.5 12a8.5 8.5 0 1 0 17 0a8.5 8.5 0 1 0-17 0",
  pulse: "M3 12h4l2.5-6 5 12 2.5-6h4",
  tune: "M4 7h10M18 7h2M4 17h4M12 17h8M14 4.5v5M8 14.5v5",
};

const ICONS = {};
for (const [name, path] of Object.entries(LINE_ICONS)) {
  ICONS[name] = `<svg class="line-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${path}"/></svg>`;
}

export function icon(name) {
  return ICONS[name] || "";
}
