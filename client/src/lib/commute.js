// 출발 시각 선택지와 시간대별 소요시간 표시를 위한 순수 함수 모음

const toMinutes = (hhmm) => {
  const [h, m] = hhmm.split(':').map(Number);
  return h * 60 + m;
};

const toHHMM = (minutes) => `${String(Math.floor(minutes / 60)).padStart(2, '0')}:${String(minutes % 60).padStart(2, '0')}`;

// start~end(포함)를 step분 간격 'HH:MM' 목록으로 만든다. 서버도 15분 단위로 캐시하므로 기본 15분.
export const buildTimeOptions = (start, end, step = 15) => {
  const from = toMinutes(start);
  const to = toMinutes(end);
  if (!(step > 0) || from > to) return [];
  const options = [];
  for (let t = from; t <= to; t += step) options.push(toHHMM(t));
  return options;
};

export const MORNING_OPTIONS = buildTimeOptions('05:30', '10:30');
export const EVENING_OPTIONS = buildTimeOptions('16:00', '22:00');
export const DEFAULT_DEPART = { morning: '07:30', evening: '18:00' };

// 시간대 목록에서 고른 시각보다 덜 걸리는 가장 빠른 대안을 찾아 "몇 분 줄어드는지" 알려 준다.
export const findFasterSlot = (slots, selected) => {
  if (!Array.isArray(slots) || slots.length === 0) return null;
  const current = slots.find((s) => s.depart === selected);
  if (!current || !Number.isFinite(current.minutes)) return null;
  let best = null;
  for (const slot of slots) {
    if (slot.depart === selected || !Number.isFinite(slot.minutes)) continue;
    const saved = current.minutes - slot.minutes;
    if (saved > 0 && (!best || saved > best.saved)) best = { depart: slot.depart, saved };
  }
  return best;
};
