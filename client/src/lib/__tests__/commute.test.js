import test from 'node:test';
import assert from 'node:assert/strict';
import { buildTimeOptions, findFasterSlot, MORNING_OPTIONS, EVENING_OPTIONS, DEFAULT_DEPART } from '../commute.js';

test('15분 간격 선택지를 만든다', () => {
  assert.deepEqual(buildTimeOptions('07:00', '08:00'), ['07:00', '07:15', '07:30', '07:45', '08:00']);
});

test('시작이 끝보다 늦거나 간격이 잘못되면 빈 목록', () => {
  assert.deepEqual(buildTimeOptions('09:00', '08:00'), []);
  assert.deepEqual(buildTimeOptions('07:00', '08:00', 0), []);
});

test('기본 출발 시각이 선택지 안에 있다', () => {
  assert.ok(MORNING_OPTIONS.includes(DEFAULT_DEPART.morning));
  assert.ok(EVENING_OPTIONS.includes(DEFAULT_DEPART.evening));
});

test('더 빨리 도착하는 대안 시각과 줄어드는 분을 찾는다', () => {
  const slots = [
    { depart: '07:00', minutes: 38 },
    { depart: '07:30', minutes: 52 },
    { depart: '08:00', minutes: 61 },
  ];
  assert.deepEqual(findFasterSlot(slots, '07:30'), { depart: '07:00', saved: 14 });
});

test('고른 시각이 가장 빠르면 대안이 없다', () => {
  const slots = [{ depart: '07:00', minutes: 50 }, { depart: '07:30', minutes: 40 }];
  assert.equal(findFasterSlot(slots, '07:30'), null);
});

test('목록이 비었거나 고른 시각이 없으면 null', () => {
  assert.equal(findFasterSlot([], '07:30'), null);
  assert.equal(findFasterSlot(undefined, '07:30'), null);
  assert.equal(findFasterSlot([{ depart: '07:00', minutes: 30 }], '07:30'), null);
});
