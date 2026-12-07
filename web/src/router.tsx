import { createRootRoute, createRoute, createRouter } from "@tanstack/react-router";
import { z } from "zod";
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

/** Positive integer epoch seconds, or undefined. Empty strings and junk become undefined, never 0. */
const optionalEpochSeconds = z
  .preprocess((value) => {
    if (typeof value === "number") return value;
    if (typeof value === "string" && /^\d+$/.test(value.trim())) return Number(value.trim());
    return undefined;
  }, z.number().int().positive().optional())
  .catch(undefined);

export const searchSchema = z.object({
  mode: z.enum(["replay", "live"]).catch("replay"),
  recording: optionalNonEmptyString,
  asOf: optionalEpochSeconds,
  corridor: optionalNonEmptyString,
  selected: optionalNonEmptyString,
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
