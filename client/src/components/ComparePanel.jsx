import { useEffect, useState } from 'react';
import { X, Search, Loader2, Scale, Trash2, AlertTriangle } from 'lucide-react';
import { MAX_COMPARE, complexId, addCandidate, removeCandidate, bestIndexes, describeRoute } from '../lib/compare';
import { getRequestErrorMessage } from '../lib/errors';

const SEARCH_DEBOUNCE_MS = 250;

// 후보 단지(최대 5곳)를 같은 조건으로 나란히 비교한다.
// 조건(직장·연봉·출발 시각·면적 등)은 메인 화면 입력을 그대로 쓴다.
export default function ComparePanel({ isOpen, onClose, apiBaseUrl, fetchWithTimeout, buildPayload, candidates, setCandidates, mode }) {
  const [query, setQuery] = useState('');
  const [suggestions, setSuggestions] = useState([]);
  const [searching, setSearching] = useState(false);
  const [comparing, setComparing] = useState(false);
  const [error, setError] = useState(null);
  const [result, setResult] = useState(null);

  useEffect(() => {
    const term = query.trim();
    if (term.length < 2) { setSuggestions([]); return undefined; }
    let cancelled = false;
    const timer = setTimeout(async () => {
      setSearching(true);
      try {
        const res = await fetchWithTimeout(`${apiBaseUrl}/api/complexes/search?q=${encodeURIComponent(term)}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (!cancelled) setSuggestions(Array.isArray(data) ? data : []);
      } catch {
        if (!cancelled) setSuggestions([]);
      } finally {
        if (!cancelled) setSearching(false);
      }
    }, SEARCH_DEBOUNCE_MS);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [query, apiBaseUrl, fetchWithTimeout]);

  if (!isOpen) return null;

  const pick = (c) => {
    setCandidates((list) => addCandidate(list, c));
    setQuery(''); setSuggestions([]);
  };

  const runCompare = async () => {
    setError(null);
    const built = buildPayload();
    if (built.error) { setError(built.error); return; }
    setComparing(true);
    try {
      const payload = { ...built.payload, complexes: candidates.map(({ name, dong, city_code }) => ({ name, dong, city_code })) };
      const res = await fetchWithTimeout(`${apiBaseUrl}/api/compare`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }, 30000);
      if (!res.ok) { const e = new Error(`HTTP ${res.status}`); e.status = res.status; throw e; }
      const data = await res.json();
      if (!data || !Array.isArray(data.results)) throw new Error('INVALID_RESPONSE');
      setResult(data);
    } catch (e) {
      setError(getRequestErrorMessage(e, '비교에 실패했습니다. 잠시 후 다시 시도해 주세요.'));
    } finally {
      setComparing(false);
    }
  };

  const rows = result?.results || [];
  const couple = mode === 'couple';
  const metrics = [
    { label: '종합 순위', get: (r) => r.rank, fmt: (v) => `${v}위` },
    { label: '시세', get: () => null, fmt: (_, r) => r.complexes[0].display_price_value, plain: true },
    { label: '월 고정비', get: (r) => r.complexes[0].fixed_monthly_exp, fmt: (v) => `${v.toLocaleString()}만` },
    { label: couple ? '나 출근' : '출근', get: (r) => r.commute_morning_1, fmt: (v) => `${v}분` },
    { label: couple ? '나 퇴근' : '퇴근', get: (r) => r.commute_evening_1, fmt: (v) => `${v}분` },
    ...(couple ? [
      { label: '짝 출근', get: (r) => r.commute_morning_2, fmt: (v) => `${v}분` },
      { label: '짝 퇴근', get: (r) => r.commute_evening_2, fmt: (v) => `${v}분` },
    ] : []),
    { label: '출퇴근 시간 비용', get: (r) => r.complexes[0].hidden_life_cost, fmt: (v) => `${v.toLocaleString()}만` },
    { label: '월 총비용', get: (r) => r.total_cost, fmt: (v) => `${v.toLocaleString()}만` },
  ];

  return (
    <div className="fixed inset-0 z-[9999] flex items-end md:items-center justify-center" onClick={onClose}>
      <div className="absolute inset-0 bg-slate-900/70 backdrop-blur-md" />
      <div className="relative bg-white w-full md:w-[760px] md:max-h-[88dvh] max-h-[93dvh] md:rounded-[2rem] rounded-t-[2rem] shadow-2xl overflow-hidden flex flex-col" onClick={(e) => e.stopPropagation()} role="dialog" aria-label="후보 단지 비교">
        <div className="px-6 pt-5 pb-4 border-b border-gray-100 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Scale size={18} className="text-blue-600" />
            <span className="text-[16px] font-black tracking-tight">후보 단지 비교</span>
            <span className="hidden sm:inline text-[10px] font-bold text-gray-400">최대 {MAX_COMPARE}곳 · 메인 화면 조건 그대로</span>
          </div>
          <button onClick={onClose} aria-label="비교 닫기" className="w-10 h-10 shrink-0 flex items-center justify-center bg-gray-100 rounded-full hover:bg-gray-200"><X size={18} className="text-gray-500" /></button>
        </div>

        <div className="flex-1 overflow-y-auto overscroll-contain px-5 md:px-6 pt-4 pb-[calc(1rem+env(safe-area-inset-bottom))] space-y-4">
          <div className="relative">
            <div className="flex items-center gap-2 rounded-xl border border-gray-200 px-3 py-2.5 focus-within:border-blue-400">
              <Search size={16} className="text-gray-400" />
              <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="단지 이름으로 찾기 (예: 래미안)" aria-label="단지 이름 검색"
                disabled={candidates.length >= MAX_COMPARE}
                className="flex-1 min-w-0 py-1 text-[13px] font-bold outline-none bg-transparent disabled:cursor-not-allowed" />
              {searching && <Loader2 size={14} className="animate-spin text-gray-400" />}
            </div>
            {suggestions.length > 0 && (
              <ul className="absolute left-0 right-0 mt-1 max-h-60 overflow-y-auto rounded-xl border border-gray-100 bg-white shadow-xl z-10">
                {suggestions.map((s) => (
                  <li key={complexId(s)}>
                    <button onClick={() => pick(s)} className="w-full text-left px-3 py-2 hover:bg-blue-50">
                      <span className="text-[13px] font-black">{s.name}</span>
                      <span className="ml-2 text-[11px] font-bold text-gray-400">{s.region} {s.dong} · 최근 거래 {s.deals}건</span>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="flex flex-wrap gap-2">
            {candidates.length === 0 && <p className="text-[12px] font-bold text-gray-400">비교할 단지를 검색해 담거나, 추천 결과에서 "비교 담기"를 눌러 주세요.</p>}
            {candidates.map((c) => (
              <span key={complexId(c)} className="inline-flex items-center gap-1.5 rounded-full bg-gray-100 pl-3 pr-1 py-0.5 text-[12px] font-black">
                {c.name}<span className="font-bold text-gray-400">{c.dong}</span>
                <button onClick={() => setCandidates((list) => removeCandidate(list, complexId(c)))} aria-label={`${c.name} 빼기`} className="w-9 h-9 flex items-center justify-center rounded-full active:bg-gray-200"><Trash2 size={14} className="text-gray-400 hover:text-red-500" /></button>
              </span>
            ))}
          </div>

          {error && <div className="rounded-xl border border-red-100 bg-red-50 p-3 text-[12px] font-bold text-red-700" role="alert">{error}</div>}

          <button onClick={runCompare} disabled={comparing || candidates.length === 0}
            className="w-full bg-gray-900 text-white font-black py-3 rounded-xl disabled:opacity-40 flex items-center justify-center gap-2">
            {comparing ? <Loader2 size={18} className="animate-spin" /> : <Scale size={18} />}<span>{candidates.length}곳 비교하기</span>
          </button>

          {rows.length > 0 && (
            <div className="overflow-x-auto rounded-xl border border-gray-100">
              <table className="w-full text-[12px]">
                <thead>
                  <tr className="bg-gray-50">
                    <th className="sticky left-0 bg-gray-50 px-3 py-2 text-left font-black text-gray-500">항목</th>
                    {rows.map((r) => (
                      <th key={`${r.city_code}|${r.dong}|${r.name}`} className="px-3 py-2 text-left font-black min-w-[120px]">
                        {r.name}<div className="text-[10px] font-bold text-gray-400">{r.dong}</div>
                        {r.over_budget && <div className="mt-0.5 inline-flex items-center gap-1 text-[10px] font-black text-amber-600"><AlertTriangle size={10} />예산 초과</div>}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {metrics.map((m) => {
                    const values = rows.map(m.get);
                    const best = m.plain ? [] : bestIndexes(values);
                    return (
                      <tr key={m.label} className="border-t border-gray-50">
                        <td className="sticky left-0 bg-white px-3 py-2 font-bold text-gray-500 whitespace-nowrap">{m.label}</td>
                        {rows.map((r, i) => (
                          <td key={i} className={`px-3 py-2 font-black ${best.includes(i) ? 'text-blue-600 bg-blue-50/60' : 'text-gray-800'}`}>
                            {m.plain || Number.isFinite(values[i]) ? m.fmt(values[i], r) : '-'}
                          </td>
                        ))}
                      </tr>
                    );
                  })}
                  {rows.some((r) => r.commute_detail_1 || r.commute_detail_2) && <tr className="border-t border-gray-50">
                    <td className="sticky left-0 bg-white px-3 py-2 font-bold text-gray-500 whitespace-nowrap">대중교통 경로</td>
                    {rows.map((r, i) => (
                      <td key={i} className="px-3 py-2 text-[11px] font-bold text-gray-600">
                        {describeRoute(r.commute_detail_1) || '-'}
                        {couple && r.commute_detail_2 && <div className="mt-1 text-gray-400">짝: {describeRoute(r.commute_detail_2)}</div>}
                      </td>
                    ))}
                  </tr>}
                </tbody>
              </table>
              <p className="px-3 py-2 text-[10px] font-bold text-gray-400">파란 칸이 가장 유리한 값입니다. 시세는 최근 12개월 실거래, 출퇴근은 고른 출발 시각 기준 예상입니다.</p>
            </div>
          )}

          {result?.missing?.length > 0 && (
            <p className="text-[11px] font-bold text-amber-700">
              조건에 맞는 최근 거래가 부족해 뺀 단지: {result.missing.map((m) => m.name).join(', ')} (면적·주거 형태 조건을 넓히면 나올 수 있어요)
            </p>
          )}
        </div>
      </div>
    </div>
  );
}
