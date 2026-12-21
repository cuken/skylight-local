/*
 * What the models have been doing, and what it likely cost (#167).
 *
 * The page is built around one question — "is this worth what it costs?" — so
 * it leads with the total and then shows the two breakdowns that can be acted
 * on: by feature (is Magic Import earning its keep?) and by model (switching a
 * binding is the lever).
 *
 * Two honesty rules it inherits from the service:
 *
 *   * a model with no published rate reports **no cost**, not zero. The page
 *     says "at least" and names the models it could not price, because a usage
 *     page that quietly reports fiction is worse than one admitting a gap.
 *   * local models are free in money and not free in time, so seconds sit
 *     beside cost everywhere rather than being a detail.
 */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api, type LLMUsage } from "../api";
import { EmptyState, ErrorNote, PageHead } from "../components/ui";

const WINDOWS = [
  { days: 7, label: "7 days" },
  { days: 30, label: "30 days" },
  { days: 90, label: "90 days" },
];

function money(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  if (value === 0) return "$0.00";
  // Sub-cent totals are the normal case early on, and rounding them to $0.00
  // would read as "nothing is being recorded".
  return value < 0.01 ? `$${value.toFixed(4)}` : `$${value.toFixed(2)}`;
}

function thousands(value: number): string {
  return value.toLocaleString();
}

export function ModelUsageScreen() {
  const [days, setDays] = useState(30);
  const usage = useQuery({
    queryKey: ["llmUsage", days],
    queryFn: () => api.get<LLMUsage>(`/llm_usage?days=${days}`),
  });

  const data = usage.data;
  const busiest = Math.max(1, ...(data?.days ?? []).map((d) => d.calls));
  // Declared with a default server-side, so it is always present in practice;
  // the schema types it optional and the page should not crash on the day a
  // provider is added and the field is briefly absent.
  const unpriced = data?.total.unpriced_models ?? [];

  return (
    <div className="screen">
      <PageHead title="Model usage" />

      <div className="usage-windows" role="group" aria-label="Time range">
        {WINDOWS.map((w) => (
          <button
            key={w.days}
            className={`btn${w.days === days ? " primary" : ""}`}
            aria-pressed={w.days === days}
            onClick={() => setDays(w.days)}
          >
            {w.label}
          </button>
        ))}
      </div>

      <ErrorNote error={usage.error} />
      {usage.isPending ? <div className="faint">Counting…</div> : null}

      {data && data.total.calls === 0 ? (
        <EmptyState emoji="📊">
          Nothing has used a model in this window.
        </EmptyState>
      ) : null}

      {data && data.total.calls > 0 ? (
        <>
          <div className="usage-totals">
            <div className="usage-figure">
              <strong>
                {unpriced.length > 0 ? "at least " : ""}
                {money(data.total.cost)}
              </strong>
              <small className="muted">estimated</small>
            </div>
            <div className="usage-figure">
              <strong>{thousands(data.total.calls)}</strong>
              <small className="muted">
                {data.total.calls === 1 ? "call" : "calls"}
                {data.total.failed > 0 ? `, ${data.total.failed} failed` : ""}
              </small>
            </div>
            <div className="usage-figure">
              <strong>{thousands(data.total.input_tokens
                                 + data.total.output_tokens)}</strong>
              <small className="muted">tokens</small>
            </div>
            <div className="usage-figure">
              <strong>{Math.round(data.total.seconds)}s</strong>
              <small className="muted">spent waiting</small>
            </div>
          </div>

          {data.rates_as_of ? (
            <p className="muted">
              Prices from {data.rates_source}, checked {data.rates_as_of}.
            </p>
          ) : null}

          {unpriced.length > 0 ? (
            <p className="muted">
              No published rate for {unpriced.join(", ")}, so
              their usage is counted but not costed.
            </p>
          ) : null}

          <h3>By day</h3>
          <ul className="usage-days">
            {data.days.map((day) => (
              <li key={day.day}>
                <span className="usage-day">{day.day.slice(5)}</span>
                <span className="usage-bar">
                  {/* Width against the busiest day, so a quiet week still has
                      shape rather than a row of slivers. */}
                  <span style={{ width: `${(day.calls / busiest) * 100}%` }} />
                </span>
                <span className="usage-count">{day.calls}</span>
              </li>
            ))}
          </ul>

          <h3>By feature</h3>
          <table className="usage-table">
            <thead>
              <tr><th>Feature</th><th>Calls</th><th>Tokens</th><th>Time</th></tr>
            </thead>
            <tbody>
              {data.tasks.map((task) => (
                <tr key={task.task}>
                  <td>{task.task.replace(/_/g, " ")}</td>
                  <td>
                    {thousands(task.calls)}
                    {task.failed > 0 ? (
                      <small className="muted"> ({task.failed} failed)</small>
                    ) : null}
                  </td>
                  <td>{thousands(task.input_tokens + task.output_tokens)}</td>
                  <td>{Math.round(task.seconds)}s</td>
                </tr>
              ))}
            </tbody>
          </table>

          <h3>By model</h3>
          <table className="usage-table">
            <thead>
              <tr><th>Model</th><th>Calls</th><th>Tokens</th><th>Cost</th></tr>
            </thead>
            <tbody>
              {data.models.map((model) => (
                <tr key={`${model.provider}/${model.model}`}>
                  <td>
                    {model.model}
                    <small className="muted"> · {model.provider}</small>
                  </td>
                  <td>{thousands(model.calls)}</td>
                  <td>
                    {thousands(model.input_tokens)} in ·{" "}
                    {thousands(model.output_tokens)} out
                  </td>
                  <td>
                    {model.cost === null ? (
                      <span className="muted" title="No published rate here">
                        unpriced
                      </span>
                    ) : money(model.cost)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      ) : null}
    </div>
  );
}
