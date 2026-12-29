import type { Place } from '../types/api';

interface PhotonFeature {
    geometry: { type: 'Point'; coordinates: [number, number] };
    properties: { name?: string };
}

export const PLACES: Place[] = [
    { label: 'Trường Đại học Ngân hàng', lngLat: [106.7622, 10.8572] },
    { label: 'Trường Đại học Công nghệ Kỹ thuật', lngLat: [106.7726, 10.8528] },
    { label: 'Vincom Plaza Thủ Đức', lngLat: [106.7652, 10.8499] },
    { label: 'Ga Metro Thủ Đức', lngLat: [106.7717, 10.8464] },
    { label: 'Ga Metro Bình Thái', lngLat: [106.7639, 10.8326] },
];

const THU_DUC_BOUNDS = [106.72, 10.80, 106.80, 10.88]; // [west, south, east, north]

const normalize = (s: string) => s.normalize('NFC').trim().toLowerCase();

// giữ kết quả đứng trước (ưu tiên địa điểm của nhóm)
function uniqueByLabel(places: Place[]): Place[] {
    const seen = new Set<string>();
    return places.filter((p) => {
        const key = normalize(p.label);
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
    });
}

export async function searchPlaces(query: string, signal?: AbortSignal): Promise<Place[]> {
    const q = query.trim();
    if (!q) return PLACES;

    const local = PLACES.filter((p) => normalize(p.label).includes(normalize(q)));
    if (q.length < 3) return local;

    try {
        const params = new URLSearchParams({ q, limit: '8', bbox: THU_DUC_BOUNDS.join(',') });
        const res = await fetch(`https://photon.komoot.io/api/?${params}`, { signal });
        if (!res.ok) throw new Error(`Photon API error: ${res.status}`);
        const data = (await res.json()) as { features: PhotonFeature[] };

        const remote: Place[] = data.features.flatMap((f) =>
            f.properties.name
                ? [{ label: f.properties.name, lngLat: f.geometry.coordinates }]
                : [],
        );
        return uniqueByLabel([...local, ...remote]);
    } catch (err) {
        if (signal?.aborted) throw err; // request cũ bị hủy, không phải lỗi
        console.warn(err);
        return local;
    }
}