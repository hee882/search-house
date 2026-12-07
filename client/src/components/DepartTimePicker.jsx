import { Clock } from 'lucide-react';
import { MORNING_OPTIONS, EVENING_OPTIONS } from '../lib/commute';

// 출근·퇴근 출발 시각 선택. 자차는 이 시각 그대로 경로를 조회하고, 대중교통은 시간대 혼잡 보정에 쓴다.
export default function DepartTimePicker({ morning, evening, onChange, who, accent = 'blue' }) {
  const ring = accent === 'pink' ? 'focus:ring-pink-500/20' : 'focus:ring-blue-500/20';
  const labelColor = accent === 'pink' ? 'text-pink-400' : 'text-gray-400';
  const select = `w-full pl-8 pr-2 py-2 bg-gray-50 border-none rounded-xl text-[12px] font-black outline-none focus:ring-2 ${ring}`;
  return (
    <div className="flex gap-2">
      <label className="flex-1 space-y-1">
        <span className={`block text-[10px] font-black ${labelColor} uppercase tracking-widest pl-1`}>출근 출발</span>
        <span className="relative block">
          <Clock className="absolute left-3 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-gray-300" />
          <select aria-label={`${who} 출근 출발 시각`} value={morning} onChange={(e) => onChange({ morning: e.target.value, evening })} className={select}>
            {MORNING_OPTIONS.map((t) => <option key={t} value={t}>{t}</option>)}
          </select>
        </span>
      </label>
      <label className="flex-1 space-y-1">
        <span className={`block text-[10px] font-black ${labelColor} uppercase tracking-widest pl-1`}>퇴근 출발</span>
        <span className="relative block">
          <Clock className="absolute left-3 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-gray-300" />
          <select aria-label={`${who} 퇴근 출발 시각`} value={evening} onChange={(e) => onChange({ morning, evening: e.target.value })} className={select}>
            {EVENING_OPTIONS.map((t) => <option key={t} value={t}>{t}</option>)}
          </select>
        </span>
      </label>
    </div>
  );
}
