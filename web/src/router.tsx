import { createRootRoute, createRoute, createRouter } from "@tanstack/react-router";
import { z } from "zod";
import { EVIDENCE_KIND_META } from "./lib/time";
import type { EvidenceKind } from "./api/client";
import { App } from "./App";

/** Non-empty string, or undefined. TanStack parses `?x=123` as a number, so numeric ids are stringified back. */
const optionalNonEmptyString = z
  .preprocess((value) => {
    if (typeof value === "number" && Number.isFinite(value)) return String(value);
    if (typeof value === "string") {
      const trimmed = value.trim();
      return trimmed === "" ? undefined : trimmed;
    }
    return undefined;
  }, z.string().min(1).optional())
  .catch(undefined);

// Preserve the difference between an omitted time and an invalid link.
// Ten-digit seconds cover the recordings while excluding millisecond timestamps.
const optionalEpochSeconds = z.preprocess(
  (value) => typeof value === "string" && /^\d+$/.test(value.trim()) ? Number(value) : value,
  z.number().int().positive().max(9_999_999_999).nullish(),
).catch(null);

export const searchSchema = z.object({
  mode: z.enum(["replay", "live"]).catch("replay"),
  recording: optionalNonEmptyString,
  asOf: optionalEpochSeconds,
  corridor: optionalNonEmptyString,
  selected: optionalNonEmptyString,
  kind: z.enum(Object.keys(EVIDENCE_KIND_META) as EvidenceKind[]).optional().catch(undefined),
});

export type AppSearch = z.infer<typeof searchSchema>;

const rootRoute = createRootRoute();

const indexRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  validateSearch: (search: Record<string, unknown>): AppSearch => searchSchema.parse(search),
  component: App,
});

export const router = createRouter({ routeTree: rootRoute.addChildren([indexRoute]) });

declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router;
  }
}
