import React, { useEffect, useState } from 'react';
import { Box, Dialog, Typography } from '@mui/material';
import { shotsApi } from '../../services/api';
import { RetakeTimecode } from '../../types';

/**
 * リテイクのペイント画像(R05)。
 * has_paint が真の時だけバイト口から取って出す(一覧に本体は載らぬ)。
 * 旧応答で paint_image(base64/URL)が載っている場合はそれを使う(後方互換)。
 * 焼き込み済み(透過でない)画像は参考画像の上に重ねず、そのまま1枚で出す。
 * サムネイルをクリックで原寸に近い大きさで拡大表示する。
 */
export const RetakePaintImage: React.FC<{ tc: RetakeTimecode }> = ({ tc }) => {
    const [src, setSrc] = useState<string | null>(null);
    const [failed, setFailed] = useState(false);
    const [open, setOpen] = useState(false);

    useEffect(() => {
        let objectUrl: string | null = null;
        let cancelled = false;
        setFailed(false);
        setSrc(null);
        if (tc.has_paint) {
            shotsApi.getRetakeTimecodePaint(tc.id)
                .then((blob: Blob) => {
                    if (cancelled) return;
                    objectUrl = URL.createObjectURL(blob);
                    setSrc(objectUrl);
                })
                .catch(() => { if (!cancelled) setFailed(true); });
        } else if (tc.paint_image) {
            const v = tc.paint_image;
            setSrc(/^(data:|https?:|\/)/.test(v) ? v : `data:${tc.paint_mime || 'image/png'};base64,${v}`);
        }
        return () => {
            cancelled = true;
            if (objectUrl) URL.revokeObjectURL(objectUrl);
        };
    }, [tc.id, tc.has_paint, tc.paint_image, tc.paint_mime]);

    if (!tc.has_paint && !tc.paint_image) return null;
    if (failed) {
        return <Typography variant="caption" color="error">画像を取得できませんでした</Typography>;
    }
    if (!src) return null;

    return (
        <>
            <Box
                component="img"
                src={src}
                alt="ペイント画像"
                onClick={() => setOpen(true)}
                sx={{ maxWidth: 160, maxHeight: 120, objectFit: 'contain', cursor: 'zoom-in', borderRadius: 1, border: '1px solid', borderColor: 'divider', bgcolor: 'background.paper' }}
            />
            <Dialog open={open} onClose={() => setOpen(false)} maxWidth="xl">
                <Box component="img" src={src} alt="ペイント画像" onClick={() => setOpen(false)} sx={{ maxWidth: '90vw', maxHeight: '90vh', objectFit: 'contain', cursor: 'zoom-out' }} />
            </Dialog>
        </>
    );
};
