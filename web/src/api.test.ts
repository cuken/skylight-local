/*
 * The fetch wrapper.
 *
 * Its job is to turn the server's error envelope into something the UI can act
 * on. Screens surface `error.message` directly, and several of those messages
 * carry the specific thing that is wrong — "3 chores and 12 ledger entries" —
 * so losing them costs real information.
 */
import { beforeEach, describe, expect, it } from "vitest";

import { ApiError, api, clearToken, setToken, staticToken } from "./api";
import { ApiFailure, mockApi } from "./test/server";

describe("api", () => {
  beforeEach(() => clearToken());

  it("sends the bearer token when there is one", async () => {
    const server = mockApi({ "/household": { id: 1 } });
    setToken("sekrit");
    await api.get("/household");
    expect(server.lastCall("GET", "/household")?.headers.get("Authorization"))
      .toBe("Bearer sekrit");
  });

  it("sends no Authorization header when signed out", async () => {
    const server = mockApi({ "/household": { id: 1 } });
    await api.get("/household");
    expect(server.lastCall("GET", "/household")?.headers.get("Authorization"))
      .toBeNull();
  });

  it("turns the error envelope into an ApiError", async () => {
    mockApi({
      "DELETE /profiles/1": new ApiFailure(
        409, "profile_in_use",
        "Profile still has 3 chores, 12 ledger entries.", "reassign_to"),
    });
    await expect(api.del("/profiles/1")).rejects.toSatisfy((error: unknown) => {
      expect(error).toBeInstanceOf(ApiError);
      const failure = error as ApiError;
      expect(failure.status).toBe(409);
      expect(failure.code).toBe("profile_in_use");
      expect(failure.field).toBe("reassign_to");
      // The detail is the point: a generic "conflict" would be useless.
      expect(failure.message).toContain("12 ledger entries");
      return true;
    });
  });

  it("still raises something usable when the body is not an envelope", async () => {
    mockApi({ "/household": new ApiFailure(500, "", "") });
    await expect(api.get("/household")).rejects.toBeInstanceOf(ApiError);
  });

  it("does not set Content-Type on an upload", async () => {
    // The browser must choose the multipart boundary itself; setting the
    // header by hand produces a body the server cannot parse.
    const server = mockApi({ "POST /photos": { uploaded: [], rejected: [] } });
    await api.uploadMany("/photos", [new File(["x"], "a.png")]);
    const sent = server.lastCall("POST", "/photos");
    expect(sent?.headers.get("Content-Type")).toBeNull();
    expect(sent?.body).toBeInstanceOf(FormData);
  });

  it("keeps the static token out of the OIDC path", () => {
    setToken("shared");
    expect(staticToken()).toBe("shared");
    clearToken();
    expect(staticToken()).toBeNull();
  });
});
