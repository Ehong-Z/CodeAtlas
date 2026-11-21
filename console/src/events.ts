import type { AtlasEvent } from './types.ts';

export function validEvent(value: unknown): value is AtlasEvent {
  if (!value || typeof value !== 'object') return false;
  const event = value as Record<string, unknown>;
  return typeof event.type === 'string' && Number.isSafeInteger(event.sequence)
    && (event.sequence as number) >= 0
    && (typeof event.event_id === 'string' || typeof event.event_id === 'number');
}

export function mergeEvents(previous: AtlasEvent[], incoming: AtlasEvent[]): AtlasEvent[] {
  const identifiers = new Set<string>();
  const sequences = new Set<number>();
  const merged: AtlasEvent[] = [];
  for (const event of [...previous, ...incoming].filter(validEvent).sort((left, right) => left.sequence - right.sequence)) {
    const identifier = String(event.event_id);
    if (identifiers.has(identifier) || sequences.has(event.sequence)) continue;
    identifiers.add(identifier);
    sequences.add(event.sequence);
    merged.push(event);
  }
  return merged;
}

export function lastSequence(events: AtlasEvent[]): number {
  return events.reduce((latest, event) => Math.max(latest, event.sequence), -1);
}
