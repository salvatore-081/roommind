import { LitElement, html, css, nothing } from "lit";
import { customElement, property, state } from "lit/decorators.js";
import type { HomeAssistant } from "../types";
import { localize, type TranslationKey } from "../utils/localize";
import { formatHours } from "../utils/format";
import { isAdmin, isEditableSchedule, loadSchedule, saveSchedule } from "../utils/schedule-api";
import { hm, parseTime } from "../utils/schedule-week";
import {
  applySuggestion,
  savesHeating,
  weekdaysText,
  type ScheduleSuggestion,
  type ScheduleSuggestions,
  type SuggestionKind,
} from "../utils/schedule-suggestions";
import { showToast } from "../utils/toast";
import { tokens } from "../styles/tokens";
import "./shared/rs-list-card";
import "./shared/rs-list-row";

const HEADING: Record<SuggestionKind, TranslationKey> = {
  shorten_end: "suggestions.shorten_end",
  shorten_start: "suggestions.shorten_start",
  remove_block: "suggestions.remove_block",
  pause: "suggestions.pause",
  extend_end: "suggestions.extend_end",
  extend_start: "suggestions.extend_start",
  add_block: "suggestions.add_block",
};

interface Item {
  entityId: string;
  suggestion: ScheduleSuggestion;
}

/**
 * Card of a room: what its occupancy history suggests changing in its schedules (a block that
 * ends after everybody left, a room used after the block is over, …). Admins apply a suggestion
 * to the schedule helper or dismiss it. Renders nothing while there is no suggestion.
 */
@customElement("rs-schedule-suggestions")
export class RsScheduleSuggestions extends LitElement {
  @property({ attribute: false }) public hass!: HomeAssistant;
  @property({ type: String }) public roomId = "";
  /** The room's schedules (entity ids); a change reloads the suggestions. */
  @property({ attribute: false }) public schedules: string[] = [];

  @state() private _data: ScheduleSuggestions | null = null;
  @state() private _busy = false;

  static styles = [
    tokens,
    css`
      :host {
        display: block;
        min-width: 0;
      }

      :host([hidden]) {
        display: none;
      }

      .actions {
        display: flex;
        gap: var(--rs-space-1);
        flex: none;
      }
    `,
  ];

  protected willUpdate(changed: Map<string, unknown>) {
    const before = changed.get("schedules") as string[] | undefined;
    const schedulesChanged =
      changed.has("schedules") && (before ?? []).join() !== this.schedules.join();
    if (changed.has("roomId") || schedulesChanged) void this._load();
  }

  protected updated() {
    // No suggestion, no card: also no gap in the page's column
    this.toggleAttribute("hidden", this._items().length === 0);
  }

  private async _load() {
    const roomId = this.roomId;
    if (!roomId) return;
    try {
      const data = await this.hass.callWS<ScheduleSuggestions>({
        type: "roommind/schedule_suggestions/get",
        area_id: roomId,
      });
      if (roomId === this.roomId) this._data = data;
    } catch {
      // An older backend without the command: no card
      if (roomId === this.roomId) this._data = null;
    }
  }

  private _items(): Item[] {
    return (this._data?.schedules ?? []).flatMap((s) =>
      s.suggestions.map((suggestion) => ({ entityId: s.entity_id, suggestion })),
    );
  }

  render() {
    const items = this._items();
    if (!items.length) return nothing;
    const l = this.hass.language;
    return html`
      <rs-list-card
        .heading=${localize("suggestions.heading", l)}
        .info=${localize("suggestions.info", l, {
          days: this._data?.lookback_days ?? 0,
          min: this._data?.min_days ?? 0,
        })}
      >
        ${items.map((item) => this._renderItem(item))}
      </rs-list-card>
    `;
  }

  private _renderItem(item: Item) {
    const l = this.hass.language;
    const s = item.suggestion;
    const saves = savesHeating(s);
    const days = weekdaysText(s.weekdays, l, localize("suggestions.every_day", l));
    const times = { from: hm(parseTime(s.from)), to: hm(parseTime(s.to)) };
    const name =
      (this.hass.states[item.entityId]?.attributes?.friendly_name as string) || item.entityId;
    const secondary = [
      this.schedules.length > 1 ? name : "",
      localize("suggestions.evidence", l, {
        used: Math.round(s.share * s.days),
        days: s.days,
      }),
      localize(saves ? "suggestions.effect_less" : "suggestions.effect_more", l, {
        time: formatHours(Math.abs(s.minutes_per_week) / 60, l),
      }),
    ]
      .filter(Boolean)
      .join(" · ");
    const admin = isAdmin(this.hass);
    return html`
      <rs-list-row
        wrap
        .icon=${saves ? "mdi:clock-minus-outline" : "mdi:clock-plus-outline"}
        .iconColor=${saves ? "var(--rs-ok)" : "var(--rs-heat)"}
        .heading=${`${days}: ${localize(HEADING[s.kind], l, times)}`}
        .secondary=${secondary}
      >
        ${
          admin
            ? html`<div class="actions" slot="end">
                <ha-button
                  appearance="plain"
                  size="small"
                  ?disabled=${this._busy}
                  @click=${() => this._dismiss(item)}
                  >${localize("suggestions.dismiss", l)}</ha-button
                >
                ${
                  isEditableSchedule(this.hass, item.entityId)
                    ? html`<ha-button
                        size="small"
                        ?disabled=${this._busy}
                        @click=${() => this._apply(item)}
                        >${localize("suggestions.apply", l)}</ha-button
                      >`
                    : nothing
                }
              </div>`
            : nothing
        }
      </rs-list-row>
    `;
  }

  private async _run(action: () => Promise<void>, done: TranslationKey) {
    if (this._busy) return;
    const l = this.hass.language;
    this._busy = true;
    try {
      await action();
      showToast(this, localize(done, l), l);
    } catch {
      showToast(this, localize("suggestions.failed", l), l);
    } finally {
      this._busy = false;
      await this._load();
    }
  }

  private _dismiss(item: Item) {
    const { kind, weekdays, from, to } = item.suggestion;
    return this._run(
      () =>
        this.hass.callWS({
          type: "roommind/schedule_suggestions/dismiss",
          area_id: this.roomId,
          schedule_entity_id: item.entityId,
          kind,
          weekdays,
          from,
          to,
        }),
      "suggestions.dismissed",
    );
  }

  private _apply(item: Item) {
    return this._run(async () => {
      const schedule = await loadSchedule(this.hass, item.entityId);
      if (!schedule.itemId) throw new Error("read-only schedule");
      await saveSchedule(
        this.hass,
        schedule.itemId,
        schedule.name,
        schedule.icon,
        applySuggestion(schedule.week, item.suggestion),
      );
    }, "suggestions.applied");
  }
}

declare global {
  interface HTMLElementTagNameMap {
    "rs-schedule-suggestions": RsScheduleSuggestions;
  }
}
