import { findFasterSlot } from '../lib/commute';

// 자차 출근 시간대 3개를 나란히 보여 주고, 더 빠른 시각이 있으면 몇 분 줄어드는지 알려 준다.
export default function SlotHint({ slots, selected, label }) {
  if (!Array.isArray(slots) || slots.length === 0) return null;
  const faster = findFasterSlot(slots, selected);
  return (
    <div className="flex flex-wrap items-center gap-1.5 text-[9px] font-bold text-gray-400">
      {label && <span className="font-black text-gray-500">{label}</span>}
      {slots.map((s) => (
        <span key={s.depart} className={s.depart === selected ? 'text-gray-900 font-black' : ''}>
          {s.depart} 출발 {s.minutes}분
        </span>
      ))}
      {faster && <span className="text-green-600 font-black">· {faster.depart}에 나가면 {faster.saved}분 단축</span>}
    </div>
  );
}
