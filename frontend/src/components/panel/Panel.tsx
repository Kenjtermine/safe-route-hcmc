import { useEffect, useRef, useState } from 'react';
// import { PLACES } from '../../data/places';
import { searchPlaces } from '../../data/places';
import { useIsMobile } from '../../hooks/useIsMobile';
import { fmtAsOf } from '../../utils/format';
import type { Place, RouteKind, RouteOption, RouteResponse } from '../../types/api';

// const fold = (s: string) =>
//     s.normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/đ/g, 'd').toLowerCase();

const riskLevel = (p: number) =>
    p < 0.3 ? { key: 'low', text: 'Thấp' } : p < 0.6 ? { key: 'mid', text: 'Vừa' } : { key: 'high', text: 'Cao' };

function PlaceField({ kind, label, place, onChange }: {
    kind: 'origin' | 'destination'; label: string; place: Place | null; onChange: (p: Place | null) => void;
}) {
    const [q, setQ] = useState(place?.label ?? '');
    const [open, setOpen] = useState(false);
    useEffect(() => setQ(place?.label ?? ''), [place]);
    // const matches = PLACES.filter((p) => fold(p.label).includes(fold(q.trim()))).slice(0, 5);
    const [matches, setMatches] = useState<Place[]>([]);
    useEffect(() => {
        if (!open) return;
        const controller = new AbortController();
        // ô đang hiện đúng địa điểm đã chọn thì gợi ý danh sách mặc định
        const term = q === place?.label ? '' : q;
        const timer = setTimeout(async () => {
            try {
                const result = await searchPlaces(term, controller.signal);
                if (!controller.signal.aborted) setMatches(result.slice(0, 5));
            } catch (err) {
                if (!controller.signal.aborted) console.warn(err);
            }
        }, 300);
        // gõ tiếp thì hủy lượt trước
        return () => {
            clearTimeout(timer);
            controller.abort();
        };
    }, [q, open, place]);

    return (
        <div className="field">
            <span className={`dot dot--${kind}`} />
            <div className="field__body">
                <label className="label">{label}</label>
                <input value={q} placeholder="Gõ địa danh hoặc chọn trên bản đồ"
                    onChange={(e) => { setQ(e.target.value); setOpen(true); }}
                    onFocus={() => setOpen(true)} onBlur={() => setOpen(false)} />
                {open && matches.length > 0 && (
                    <ul className="suggest">
                        {matches.map((p) => (
                            <li key={p.label}>
                                <button type="button" onMouseDown={() => { onChange(p); setOpen(false); }}>{p.label}</button>
                            </li>
                        ))}
                    </ul>
                )}
            </div>
            {place && <button className="icon-btn" aria-label="Xóa" onClick={() => { onChange(null); setQ(''); }}>×</button>}
        </div>
    );
}

function RouteDetail({ route }: { route: RouteOption }) {
    // Không có đoạn rủi ro nào trong phần có dữ liệu thì chưa thể kết luận là "Thấp"
    const lv = route.has_unknown && route.max_risk === 0
        ? { key: 'unknown', text: 'Chưa đủ dữ liệu' } : riskLevel(route.max_risk);
    const unknownText = route.unknown_km > 0
        ? `${route.unknown_km.toFixed(2).replace('.', ',')} km` : 'dưới 0,01 km';
    return (
        <section className="detail" data-kind={route.kind}>
            <div className="detail__top">
                <strong>Qua {route.via.join(' & ')}</strong>
                {route.recommended && <span className="badge">Khuyến nghị</span>}
            </div>
            <p className={`row risk--${lv.key}`}>Mức rủi ro ngập: <b>{lv.text}</b></p>
            {route.has_unknown && (
                <p className="row row--warn">Thiếu dữ liệu rủi ro trên {unknownText} của tuyến.</p>
            )}
            {route.clearance_m != null && (
                <p className="row">Cao độ mặt đường cao nhất (+{route.clearance_m} m so với mực triều)</p>
            )}
            {route.explanation && <p className="explain">{route.explanation}</p>}
        </section>
    );
}

const KINDS: RouteKind[] = ['safest', 'fastest'];

function RouteCarousel({ routes, selected, onSelect }: {
    routes: RouteResponse; selected: RouteKind; onSelect: (k: RouteKind) => void;
}) {
    const ref = useRef<HTMLDivElement>(null);
    const timer = useRef(0);

    const onScroll = () => {
        window.clearTimeout(timer.current);
        timer.current = window.setTimeout(() => {
            const el = ref.current;
            if (!el) return;
            const k = KINDS[Math.round(el.scrollLeft / el.clientWidth)];
            if (k && k !== selected) onSelect(k);
        }, 90);
    };
    useEffect(() => () => window.clearTimeout(timer.current), []);

    useEffect(() => {
        const el = ref.current;
        if (!el) return;
        const i = KINDS.indexOf(selected);
        if (Math.round(el.scrollLeft / el.clientWidth) !== i) {
            el.scrollTo({ left: i * el.clientWidth, behavior: 'smooth' });
        }
    }, [selected]);

    return (
        <>
            <div className="carousel" ref={ref} onScroll={onScroll}>
                {KINDS.map((k) => {
                    const r = routes[k];
                    return (
                        <div className="slide" data-kind={k} key={k}>
                            <div className="slide__sum">
                                <span><strong>{r.duration_min}</strong> phút</span>
                                <span className="slide__dist">{r.distance_km} km</span>
                                <span className="label slide__tag">{k === 'safest' ? 'Safest' : 'Fastest'}</span>
                            </div>
                            <RouteDetail route={r} />
                        </div>
                    );
                })}
            </div>
            <div className="pager">
                {KINDS.map((k) => (
                    <button key={k} className={`pager__dot ${selected === k ? 'is-active' : ''}`}
                        aria-label={k === 'safest' ? 'Tuyến Safest' : 'Tuyến Fastest'} onClick={() => onSelect(k)} />
                ))}
            </div>
        </>
    );
}

interface Props {
    origin: Place | null; destination: Place | null;
    onOrigin: (p: Place | null) => void; onDestination: (p: Place | null) => void; onSwap: () => void;
    routes: RouteResponse | null; loading: boolean; error: string | null;
    selected: RouteKind; onSelect: (k: RouteKind) => void;
    asOf?: string | null;
}

export default function Panel(p: Props) {
    const isMobile = useIsMobile();
    const bodyRef = useRef<HTMLDivElement>(null);
    const hasSheet = !!(p.routes || p.loading || p.error);
    const asOfText = fmtAsOf(p.asOf);
    const [isMinimized, setIsMinimized] = useState(false);

    // Báo chiều cao sheet cho CSS để thanh rủi ro nằm ngay trên nó
    useEffect(() => {
        const root = document.documentElement.style;
        const el = bodyRef.current;
        if (!isMobile || !hasSheet || !el) { root.setProperty('--sheet-h', '0px'); return; }
        const ro = new ResizeObserver(() => root.setProperty('--sheet-h', `${el.offsetHeight}px`));
        ro.observe(el);
        return () => { ro.disconnect(); root.setProperty('--sheet-h', '0px'); };
    }, [isMobile, hasSheet]);

    return isMinimized? (
        <button type="button" className="panel-toggle panel-toggle--open" aria-label="Mở bảng tìm đường" onClick={() => setIsMinimized(false)}>☰</button>
    ) : (
        <aside className="panel">
            <header className="panel__head">
                <h1>SAFE ROUTE</h1>
                {asOfText && (
                    <span className='chip' title='Thời điểm dữ liệu'>
                        <span className='live' />{asOfText}
                    </span>
                )}
                <button type="button" className="panel-toggle" aria-label="Thu gọn bảng" onClick={() => setIsMinimized(true)}>✕</button>
            </header>

            <div className="places">
                <PlaceField kind="origin" label="Điểm xuất phát" place={p.origin} onChange={p.onOrigin} />
                <button className="swap" aria-label="Đổi chiều" onClick={p.onSwap}>⇅</button>
                <PlaceField kind="destination" label="Điểm đến" place={p.destination} onChange={p.onDestination} />
            </div>

            <h2 className="section">Phương án lưu thông</h2>
            <div ref={bodyRef} className={`panel__body${hasSheet ? ' has-sheet' : ''}`}>
                {p.loading && <p className="hint">Đang tìm tuyến…</p>}
                {p.error && <p className="hint hint--error">{p.error}</p>}
                {!p.routes && !p.loading && !p.error && <p className="hint">Chọn điểm đi và điểm đến để xem hai tuyến.</p>}

                {p.routes && (isMobile ? (
                    <RouteCarousel routes={p.routes} selected={p.selected} onSelect={p.onSelect} />
                ) : (
                    <>
                        <div className="tabs" role="tablist">
                            {KINDS.map((k) => (
                                <button key={k} role="tab" aria-selected={p.selected === k}
                                    className={`tab ${p.selected === k ? 'is-active' : ''}`} data-kind={k}
                                    onClick={() => p.onSelect(k)}>
                                    <span className="tab__row">
                                        <span className="label">{k === 'safest' ? 'Safest' : 'Fastest'}</span>
                                        <span className="label">{p.routes![k].distance_km} km</span>
                                    </span>
                                    <span><strong>{p.routes![k].duration_min}</strong> phút</span>
                                </button>
                            ))}
                        </div>
                        <RouteDetail route={p.routes[p.selected]} />
                    </>
                ))}
            </div>
        </aside>
    );
}