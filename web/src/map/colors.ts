/** Distinct, high-contrast stroke per Philadelphia corridor. */
export const CORRIDOR_COLORS: Record<string, string> = {
  "market-chestnut": "#4281ff",
  broad: "#14b8a6",
  girard: "#f7aa25",
  "spruce-pine": "#a563f5",
};
export const CORRIDOR_FALLBACK_COLOR = "#64748b";

export function corridorColor(corridorId: string | null | undefined): string {
  return (corridorId && CORRIDOR_COLORS[corridorId]) || CORRIDOR_FALLBACK_COLOR;
}
