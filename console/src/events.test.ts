import assert from 'node:assert/strict';
import test from 'node:test';
import { lastSequence, mergeEvents, validEvent } from './events.ts';

const event = (sequence: number, eventId = `event-${sequence}`) => ({ type: 'model_delta', sequence, event_id: eventId, text: `${sequence}` });

test('replayed and overlapping snapshots retain one event per persistent identity and sequence', () => {
  const merged = mergeEvents([event(2), event(1)], [event(1), event(2, 'other-id'), event(4, 'event-2'), event(3)]);
  assert.deepEqual(merged.map(item => item.sequence), [1, 2, 3]);
  assert.equal(lastSequence(merged), 3);
});

test('a refreshed snapshot and delayed live events merge in persistent sequence order', () => {
  assert.deepEqual(mergeEvents([event(1), event(4)], [event(3), event(2), event(4)]).map(item => item.sequence), [1, 2, 3, 4]);
  assert.equal(lastSequence([]), -1);
});

test('malformed stream identities and fractional cursors are rejected', () => {
  assert.equal(validEvent({ type: 'model_delta', sequence: 1.5, event_id: 'invalid' }), false);
  assert.equal(validEvent({ type: 'model_delta', sequence: -1, event_id: 'invalid' }), false);
  assert.equal(validEvent({ type: 'model_delta', sequence: 1 }), false);
});
