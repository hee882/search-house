// 후보 단지 비교 화면용 순수 함수 모음

export const MAX_COMPARE = 5;

export const complexId = (c) => `${c.city_code}|${c.dong}|${c.name}`;

// 이미 담겼거나 가득 차면 같은 배열을 그대로 돌려줘 불필요한 렌더를 막는다.
export const addCandidate = (list, candidate, max = MAX_COMPARE) => {
  const id = complexId(candidate);
  if (list.length >= max || list.some((c) => complexId(c) === id)) return list;
  return [...list, candidate];
};

export const removeCandidate = (list, id) => list.filter((c) => complexId(c) !== id);

// 값이 가장 작은 칸들의 위치. 비교 대상이 둘 이상일 때만 강조한다.
export const bestIndexes = (values) => {
  const numbers = values.map((v) => (Number.isFinite(v) ? v : null));
  const valid = numbers.filter((v) => v !== null);
  if (valid.length < 2) return [];
  const min = Math.min(...valid);
  return numbers.flatMap((v, i) => (v === min ? [i] : []));
};

const stationLabel = (name) => (name.endsWith('역') ? name : `${name}역`);

export const describeRoute = (detail) => {
  if (!detail) return '';
  const transfer = detail.transfers > 0 ? ` (환승 ${detail.transfers}회)` : '';
  return `도보 ${detail.walk_home}분 → ${stationLabel(detail.home_station)} → ${detail.ride}분${transfer} → ${stationLabel(detail.work_station)} → 도보 ${detail.walk_work}분`;
};
