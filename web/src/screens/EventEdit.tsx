/*
 * The edit route.
 *
 * A thin loader around `EventDialog` so that `/calendar/event/:id/edit` is a
 * real, linkable URL — the overflow menu navigates to it rather than swapping
 * a modal in place, which keeps Back doing the obvious thing.
 */
import { useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { api, type CalendarEvent, type Profile } from "../api";
import { ErrorNote } from "../components/ui";
import { EventDialog } from "./Calendar";

export function EventEditScreen() {
  const { instanceId } = useParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const eventId = Number((instanceId ?? "").slice(0, (instanceId ?? "").lastIndexOf("-")))
    || Number(instanceId);

  const event = useQuery({
    queryKey: ["event", eventId],
    queryFn: () => api.get<CalendarEvent>(`/calendar_events/${eventId}`),
    enabled: Number.isFinite(eventId),
  });
  const profiles = useQuery({
    queryKey: ["profiles"], queryFn: () => api.get<Profile[]>("/profiles"),
  });

  const back = () => navigate(`/calendar/event/${instanceId}`);

  if (event.error) return <ErrorNote error={event.error} />;
  if (!event.data) return <div className="muted">Loading…</div>;

  return (
    <EventDialog
      profiles={profiles.data ?? []}
      defaultDate={new Date(event.data.starts_at)}
      event={event.data}
      instanceId={instanceId}
      onClose={back}
      onSaved={() => {
        queryClient.invalidateQueries({ queryKey: ["events"] });
        queryClient.invalidateQueries({ queryKey: ["event", eventId] });
        queryClient.invalidateQueries({ queryKey: ["countdowns"] });
        back();
      }}
    />
  );
}
