/*
 * The photo grid.
 *
 * What is pinned here is that a tile draws from the *small* copy (#124). The
 * grid used to render the originals and lean on `loading="lazy"`, so every
 * visible tile pulled a multi-megabyte JPEG to paint it at about 150px — fine
 * for hundreds of photos, wrong for thousands, and paid twice because the wall
 * panel fetches the same files over WiFi.
 */
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { PhotosScreen } from "./Photos";
import { mockApi, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

function photo(over: Record<string, unknown> = {}) {
  return {
    id: 1, url: "/media/big.jpg", thumbnail_url: "/media/big.jpg?size=grid",
    type: "photo", caption: "Beach", liked: false, album_ids: [],
    created_at: "2026-08-17T10:00:00Z", ...over,
  };
}

function server(photos: unknown[]) {
  signedIn();
  return mockApi({ "/photos": photos, "/albums": [] });
}

describe("the grid asks for a small copy (#124)", () => {
  it("draws a tile from the thumbnail, not the original", async () => {
    server([photo()]);
    renderScreen(<PhotosScreen />);
    // By its alt text: an `<img alt="">` is presentational and has no `img`
    // role at all, which is why the fixture carries a caption.
    const img = await screen.findByRole("img", { name: "Beach" });
    expect(img.getAttribute("src")).toBe("/media/big.jpg?size=grid");
  });

  it("falls back to the original when there is no smaller copy", async () => {
    /*
     * `thumbnail_url` is null for a photo already smaller than the thumbnail,
     * so this is the ordinary path rather than a guard against a missing
     * field — and serving the original is the right answer, not a failure.
     */
    server([photo({ url: "/media/tiny.jpg", thumbnail_url: null })]);
    renderScreen(<PhotosScreen />);
    const img = await screen.findByRole("img", { name: "Beach" });
    expect(img.getAttribute("src")).toBe("/media/tiny.jpg");
  });

  it("leaves a video alone", async () => {
    /* Pillow does not open an mp4; the tile keeps its own poster frame. */
    server([photo({ type: "video", url: "/media/clip.mp4",
                    thumbnail_url: null, caption: "Clip" })]);
    renderScreen(<PhotosScreen />);
    expect(await screen.findByText("Clip")).toBeTruthy();
    expect(screen.queryByRole("img", { name: "Clip" })).toBeNull();
  });
});
