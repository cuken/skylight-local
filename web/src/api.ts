/*
 * Thin fetch wrapper over /api/v1.
 *
 * Auth is the `static` provider for now: a single shared secret, held in the
 * browser and sent as a bearer token. That is the interim credential — when the
 * Keycloak provider lands this file swaps `token()` for an OIDC access token
 * and nothing else changes.
 */

const TOKEN_KEY = "skylight.token";

/**
 * The bearer token for the current sign-in mode.
 *
 * Under OIDC this is an in-memory access token that dies with the tab. Under
 * the static provider it is the shared secret in localStorage — the interim
 * credential, kept because a household server needs a way in when Keycloak is
 * down.
 */
export async function token(): Promise<string | null> {
  return (await oidcToken()) ?? localStorage.getItem(TOKEN_KEY);
}

/** Synchronous view, for "is anyone signed in" checks only. */
export function staticToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

/**
 * Set by App once the auth mode is known; a no-op under the static provider.
 *
 * Async because an OIDC access token may need renewing first — the whole point
 * of holding a refresh token is that this can happen mid-request rather than
 * bouncing the user through a redirect.
 */
let oidcToken: () => Promise<string | null> = async () => null;
export function useOidcTokens(source: () => Promise<string | null>) {
  oidcToken = source;
}
export function setToken(value: string) {
  localStorage.setItem(TOKEN_KEY, value);
}
export function clearToken() {
  localStorage.removeItem(TOKEN_KEY);
}

/** The server's error envelope: `{ error: { code, message, field? } }`. */
export class ApiError extends Error {
  status: number;
  code: string;
  field?: string;
  constructor(status: number, code: string, message: string, field?: string) {
    super(message);
    this.status = status;
    this.code = code;
    this.field = field;
  }
}

async function request<T>(
  path: string,
  init: RequestInit = {},
  body?: unknown,
): Promise<T> {
  const headers = new Headers(init.headers);
  const bearer = await token();
  if (bearer) headers.set("Authorization", `Bearer ${bearer}`);

  let payload = init.body;
  if (body !== undefined) {
    headers.set("Content-Type", "application/json");
    payload = JSON.stringify(body);
  }

  const response = await fetch(`/api/v1${path}`, { ...init, headers, body: payload });

  if (response.status === 204) return undefined as T;

  const text = await response.text();
  const parsed = text ? JSON.parse(text) : null;

  if (!response.ok) {
    const error = parsed?.error ?? {};
    throw new ApiError(
      response.status,
      error.code ?? "error",
      error.message ?? `Request failed (${response.status})`,
      error.field,
    );
  }
  return parsed as T;
}

export const api = {
  get: <T>(path: string) => request<T>(path),
  post: <T>(path: string, body?: unknown) =>
    request<T>(path, { method: "POST" }, body ?? {}),
  patch: <T>(path: string, body: unknown) =>
    request<T>(path, { method: "PATCH" }, body),
  //: A whole-value set rather than a partial edit — used for settings that are
  //: replaced outright, like which store a household shops at (#137).
  put: <T>(path: string, body: unknown) =>
    request<T>(path, { method: "PUT" }, body),
  del: <T>(path: string) => request<T>(path, { method: "DELETE" }),

  async upload<T>(path: string, file: File): Promise<T> {
    const form = new FormData();
    form.append("file", file);
    // No Content-Type: the browser must set the multipart boundary itself.
    return request<T>(path, { method: "POST", body: form });
  },

  /** Multi-file upload. The field name is `files`, repeated. */
  async uploadMany<T>(path: string, files: File[]): Promise<T> {
    const form = new FormData();
    for (const file of files) form.append("files", file);
    return request<T>(path, { method: "POST", body: form });
  },
};

// ---------------------------------------------------------------------------
// Request bodies — generated.
//
// `src/api-schema.ts` comes from `../openapi.json` via `bun run codegen`, and
// `bun run codegen:check` fails the build if it is stale. Rename a field on a
// Pydantic body model and the call site below stops compiling, which is the
// drift #70 is about.
// ---------------------------------------------------------------------------

import type { components } from "./api-schema";

type Schema = components["schemas"];

export type RecipeCreate = Schema["RecipeCreate"];
export type RecipeUpdate = Schema["RecipeUpdate"];
export type ChoreCreate = Schema["ChoreCreate"];
export type CategoryBody = Schema["CategoryBody"];
export type AlbumCreate = Schema["AlbumCreate"];
export type AlbumUpdate = Schema["AlbumUpdate"];

// Responses — generated too, for the domains that have response models (#87).
// `*Out` is the server's own name for the shape a route returns; the alias
// keeps the app's vocabulary (`Recipe`, not `RecipeOut`) while the definition
// comes from the schema.
export type MealCategory = Schema["MealCategoryOut"];
export type RecipeSection = Schema["RecipeSectionOut"];
export type Recipe = Schema["RecipeOut"];
export type Sitting = Schema["SittingOut"];
export type Household = Schema["HouseholdOut"];
export type Profile = Schema["ProfileOut"];
export type Me = Schema["MeOut"];
export type Chore = Schema["ChoreOut"];
export type ChoresResponse = Schema["ChoresOut"];
export type ListItem = Schema["ListItemOut"];
export type TodoList = Schema["ListOut"];
export type AmazonHandoff = Schema["AmazonHandoffOut"];
export type AmazonItem = Schema["AmazonItemOut"];
export type HarrisTeeterMatch = Schema["MatchedOut"];
export type HarrisTeeterSent = Schema["SentOut"];
export type HarrisTeeterItem = Schema["SentItemOut"];
export type LLMUsage = Schema["UsageOut"];
export type KrogerStatus = Schema["StatusOut"];
export type KrogerStore = Schema["StoreOut"];
export type Reward = Schema["RewardOut"];
export type Balance = Schema["BalanceOut"];
export type CalendarEvent = Schema["CalendarEventOut"];
export type Photo = Schema["PhotoOut"];
export type Album = Schema["AlbumOut"];
export type AuthConfig = Schema["AuthConfigOut"];
export type CalendarProvider = Schema["ProviderOut"];
export type CalendarAccount = Schema["CalendarAccountOut"];
export type RemoteCalendar = Schema["RemoteCalendarOut"];
export type SourceCalendar = Schema["SourceCalendarOut"];
export type ScheduledSource = Schema["ScheduledSourceOut"];
export type SyncStatus = Schema["SyncStatusOut"];
export type Frame = Schema["FrameOut"];

// ---------------------------------------------------------------------------
// Responses — the rest, still hand-written.
//
// #87 retires these one domain at a time; meals went first, above. Its routes
// carry `response_model=`, so FastAPI publishes a real schema and the types are
// generated. The handlers behind the interfaces below are still annotated
// `-> dict`, which publishes `{"type": "object", "additionalProperties": true}`
// and gives the generator nothing to work with.
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// External calendars (#56/#57/#60/#61)
// ---------------------------------------------------------------------------

export interface SyncResult {
  created: number;
  updated: number;
  deleted: number;
  total: number;
  skipped: string[];
  pushed: number;
  conflicts: number;
  failed: number;
  full: boolean;
}
