import test from 'node:test';
import assert from 'node:assert/strict';
import { MAX_COMPARE, complexId, addCandidate, removeCandidate, bestIndexes, describeRoute } from '../compare.js';

const a = { name: '가단지', dong: '역삼동', city_code: '11680' };
const b = { name: '나단지', dong: '역삼동', city_code: '11680' };

test('단지 id 는 구 코드·동·이름으로 만든다', () => {
  assert.equal(complexId(a), '11680|역삼동|가단지');
});

test('후보를 추가하면 새 배열을 돌려주고 중복은 무시한다', () => {
  const one = addCandidate([], a);
  assert.deepEqual(one, [a]);
  assert.equal(addCandidate(one, { ...a, region: '서울 강남구' }), one);
});

test(`후보는 최대 ${MAX_COMPARE}곳까지`, () => {
  let list = [];
  for (let i = 0; i < MAX_COMPARE + 2; i++) list = addCandidate(list, { ...a, name: `단지${i}` });
  assert.equal(list.length, MAX_COMPARE);
});

test('후보를 id 로 뺀다', () => {
  assert.deepEqual(removeCandidate([a, b], complexId(a)), [b]);
});

test('가장 좋은(작은) 값의 위치를 모두 찾는다', () => {
  assert.deepEqual(bestIndexes([30, 25, 25, null]), [1, 2]);
  assert.deepEqual(bestIndexes([null, undefined]), []);
  assert.deepEqual(bestIndexes([40]), []); // 하나뿐이면 강조하지 않는다
});

test('도어투도어 경로를 한 줄로 설명한다', () => {
  const detail = { home_station: '역삼', work_station: '시청', walk_home: 4, ride: 25, walk_work: 3, transfers: 1 };
  assert.equal(describeRoute(detail), '도보 4분 → 역삼역 → 25분 (환승 1회) → 시청역 → 도보 3분');
  assert.equal(describeRoute({ ...detail, transfers: 0 }), '도보 4분 → 역삼역 → 25분 → 시청역 → 도보 3분');
  assert.equal(describeRoute(null), '');
});
