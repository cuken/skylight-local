/*
 * Photos — the library, with drag-and-drop upload and album management.
 *
 * Until this screen existed, a photo could only reach the frame by dropping a
 * file into the server's media folder, and nothing could caption it, move it or
 * remove it.
 *
 * Images are lazy-loaded because the API hands back full-size URLs: server-side
 * thumbnailing would mean a new imaging dependency, so the browser does the
 * work instead. A grid of several hundred is still fine; several thousand will
 * want real thumbnails.
 */
import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError, api, type Album, type Photo } from "../api";
import {
  Dialog, EmptyState, ErrorNote, Fab, IconButton, PageHead,
} from "../components/ui";
import { MenuItem, OverflowMenu } from "../components/OverflowMenu";
import { PencilIcon, PhotosIcon, TrashIcon } from "../components/icons";

interface UploadResult {
  uploaded: Photo[];
  rejected: { name: string; reason: string }[];
}

export function PhotosScreen() {
  const queryClient = useQueryClient();
  const fileInput = useRef<HTMLInputElement>(null);
  const [albumFilter, setAlbumFilter] = useState<number | null>(null);
  const [editing, setEditing] = useState<Photo | null>(null);
  const [newAlbum, setNewAlbum] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [rejected, setRejected] = useState<UploadResult["rejected"]>([]);

  const photos = useQuery({
    queryKey: ["photos"], queryFn: () => api.get<Photo[]>("/photos"),
  });
  const albums = useQuery({
    queryKey: ["albums"], queryFn: () => api.get<Album[]>("/albums"),
  });

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["photos"] });
    queryClient.invalidateQueries({ queryKey: ["albums"] });
    queryClient.invalidateQueries({ queryKey: ["household"] });
  };

  const upload = useMutation({
    mutationFn: (files: File[]) => api.uploadMany<UploadResult>(
      albumFilter ? `/photos?album_id=${albumFilter}` : "/photos", files),
    onSuccess: (result) => { setRejected(result.rejected); invalidate(); },
  });

  const remove = useMutation({
    mutationFn: (photo: Photo) => api.del(`/photos/${photo.id}`),
    onSuccess: invalidate,
  });

  function send(list: FileList | null) {
    const files = Array.from(list ?? []);
    if (files.length) upload.mutate(files);
  }

  const all = photos.data ?? [];
  const shown = albumFilter === null
    ? all : all.filter((p) => p.album_ids.includes(albumFilter));

  return (
    <>
      <PageHead title="Photos">
        <IconButton icon={<PhotosIcon />} label="Upload"
                    onClick={() => fileInput.current?.click()} />
        <IconButton icon={<PencilIcon />} label="New album"
                    onClick={() => setNewAlbum(true)} />
      </PageHead>

      <input
        ref={fileInput}
        type="file"
        multiple
        accept="image/png,image/jpeg,image/gif,image/webp,image/heic,video/mp4,video/quicktime"
        style={{ display: "none" }}
        onChange={(e) => { send(e.target.files); e.target.value = ""; }}
      />

      {/* Album filter strip — the same circular-icon idiom as everywhere else. */}
      <div className="album-strip">
        <button className={`chip${albumFilter === null ? " on" : ""}`}
                onClick={() => setAlbumFilter(null)}>
          All ({all.length})
        </button>
        {(albums.data ?? []).map((album) => (
          <button
            key={album.id}
            className={`chip${albumFilter === album.id ? " on" : ""}`}
            onClick={() => setAlbumFilter(album.id)}
          >
            {album.title} ({album.photos_count})
          </button>
        ))}
      </div>

      <ErrorNote error={photos.error ?? upload.error ?? remove.error} />

      {rejected.length ? (
        <div className="banner">
          Skipped {rejected.length}:{" "}
          {rejected.map((r) => `${r.name} (${r.reason})`).join(", ")}
        </div>
      ) : null}

      <div
        className={`dropzone${dragging ? " over" : ""}`}
        onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          send(e.dataTransfer.files);
        }}
      >
        {upload.isPending ? (
          <div className="muted">Uploading…</div>
        ) : shown.length === 0 ? (
          <EmptyState
            emoji="🖼️"
            action={
              <button className="btn primary"
                      onClick={() => fileInput.current?.click()}>
                Choose photos
              </button>
            }
          >
            Drop photos here to send them to the frame.
          </EmptyState>
        ) : (
          <div className="photo-grid">
            {shown.map((photo) => (
              <figure key={photo.id} className="photo">
                {photo.type === "video" ? (
                  <video src={photo.url} controls preload="metadata" />
                ) : (
                  /* The grid copy, falling back to the original (#124). Every
                     tile used to pull a multi-megabyte JPEG to paint it at
                     ~150px. `thumbnail_url` is null when a smaller file is not
                     on offer — a video, or a photo already smaller than the
                     thumbnail — so `??` here is the normal path, not a guard
                     against a missing field. */
                  <img src={photo.thumbnail_url ?? photo.url}
                       alt={photo.caption || ""}
                       loading="lazy" decoding="async" />
                )}
                <figcaption>
                  <span className="grow">{photo.caption || <em className="faint">No caption</em>}</span>
                  <OverflowMenu label={`Actions for photo ${photo.id}`}>
                    {(close) => (
                      <>
                        <MenuItem icon={<PencilIcon width={18} height={18} />}
                                  onClick={() => { close(); setEditing(photo); }}>
                          Caption &amp; album
                        </MenuItem>
                        <MenuItem danger icon={<TrashIcon width={18} height={18} />}
                                  onClick={() => { close(); remove.mutate(photo); }}>
                          Delete
                        </MenuItem>
                      </>
                    )}
                  </OverflowMenu>
                </figcaption>
              </figure>
            ))}
          </div>
        )}
      </div>

      <Fab onClick={() => fileInput.current?.click()} label="Upload photos" />

      {editing ? (
        <PhotoDialog
          photo={editing}
          albums={albums.data ?? []}
          onClose={() => setEditing(null)}
          onSaved={() => { invalidate(); setEditing(null); }}
        />
      ) : null}

      {newAlbum ? (
        <AlbumDialog onClose={() => setNewAlbum(false)}
                     onSaved={() => { invalidate(); setNewAlbum(false); }} />
      ) : null}
    </>
  );
}

function PhotoDialog({ photo, albums, onClose, onSaved }: {
  photo: Photo; albums: Album[]; onClose: () => void; onSaved: () => void;
}) {
  const [caption, setCaption] = useState(photo.caption);
  const [selected, setSelected] = useState<number[]>(photo.album_ids);

  const save = useMutation({
    mutationFn: () => api.patch(`/photos/${photo.id}`,
                                { caption, album_ids: selected }),
    onSuccess: onSaved,
  });

  const toggle = (id: number) =>
    setSelected(selected.includes(id)
      ? selected.filter((a) => a !== id) : [...selected, id]);

  return (
    <Dialog title="Photo" onClose={onClose}>
      {/* Also the small copy: this is a 260px-tall preview in a dialog, and
          the full original is no more use here than it was in the grid. */}
      <img src={photo.thumbnail_url ?? photo.url} alt="" style={{
        width: "100%", borderRadius: "var(--radius-md)", marginBottom: 14,
        maxHeight: 260, objectFit: "cover" }} />
      <div className="field">
        <label htmlFor="caption">Caption</label>
        <input id="caption" value={caption} autoFocus
               onChange={(e) => setCaption(e.target.value)} />
      </div>
      <div className="field">
        <label>Albums</label>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
          {albums.map((album) => (
            <button key={album.id}
                    className={`chip${selected.includes(album.id) ? " on" : ""}`}
                    onClick={() => toggle(album.id)}>
              {album.title}
            </button>
          ))}
        </div>
      </div>

      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError ? save.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary" disabled={save.isPending}
                onClick={() => save.mutate()}>
          {save.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    </Dialog>
  );
}

function AlbumDialog({ onClose, onSaved }: {
  onClose: () => void; onSaved: () => void;
}) {
  const [title, setTitle] = useState("");
  const create = useMutation({
    mutationFn: () => api.post("/albums", { title: title.trim() }),
    onSuccess: onSaved,
  });

  return (
    <Dialog title="New album" onClose={onClose}>
      <div className="field">
        <label htmlFor="title">Name</label>
        <input id="title" value={title} autoFocus
               onChange={(e) => setTitle(e.target.value)} />
      </div>
      {create.error ? (
        <div className="banner">{(create.error as Error).message}</div>
      ) : null}
      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary" disabled={!title.trim() || create.isPending}
                onClick={() => create.mutate()}>Save</button>
      </div>
    </Dialog>
  );
}
