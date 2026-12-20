const paths = {
  bus: "M5 17h14V6c0-3-14-3-14 0v11ZM5 12h14M5 7h14M8 14.5h.1m7.9 0h.1M7 17v3m10-3v3",
  bike: "M9 16a4 4 0 1 1-8 0 4 4 0 0 1 8 0Zm14 0a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM5 16l4-8h7l-5 8-4-10H5m14 10L15 4h-3",
  link: "M10 13a5 5 0 0 0 7 .2l3-3a5 5 0 0 0-7-7l-1.7 1.7M14 11a5 5 0 0 0-7-.2l-3 3a5 5 0 0 0 7 7l1.7-1.7",
  brief: "M6 2h8l5 5v15H5V2h1Zm8 0v6h5M9 12h6m-6 4h5",
  down: "m6 9 6 6 6-6",
  next: "m9 6 6 6-6 6",
  previous: "m15 6-6 6 6 6",
  start: "M5 5v14M18 5 8 12l10 7Z",
  end: "M19 5v14M6 5l10 7-10 7Z",
  play: "M6 4v16l13-8Z",
  pause: "M6 5h4v14H6zm8 0h4v14h-4z",
  add: "M5 12h14M12 5v14",
  minus: "M5 12h14",
  fit: "M9 4H4v5m11-5h5v5M4 15v5h5m11-5v5h-5",
  close: "m6 6 12 12M6 18 18 6",
  filter: "M3 4h18l-7 9v6l-4 2v-8Z",
  check: "m4 12 5 5L20 6",
  pin: "m9 3 12 12m-2-2-5 2-2 4-7-7 4-2 2-5M8 16l-5 5",
  key: "M4 6h2m4 0h10M4 12h2m4 0h10M4 18h2m4 0h10",
  alert: "M12 3 2 21h20L12 3Zm0 6v6m0 3h.01",
};

export function Icon({ name, size = 18 }: { name: keyof typeof paths; size?: number }) {
  return (
    <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none"
      stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
      <path d={paths[name]} fill={["play", "pause", "start", "end"].includes(name) ? "currentColor" : "none"} />
    </svg>
  );
}
