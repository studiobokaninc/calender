/**
 * 録音の停止し忘れ対策。
 * 「長時間、声がしない」または「録音が長すぎる」ときに確認を出し、応答がなければ停止・保存する。
 *
 * しきい値は実際の会議録音で検証した値（会議中に声なしと判定されたのは最長1分。
 * 停止し忘れた録音では会議後も物音が続いたため、無音判定だけでなく時間の上限も必要だった）。
 */
const MIN = 60 * 1000;
export const SILENCE_LIMIT_MS = 30 * MIN;
export const SILENCE_GRACE_MS = 5 * MIN;
export const LENGTH_LIMIT_MS = 4 * 60 * MIN;
export const LENGTH_GRACE_MS = 10 * MIN;
/** 「続ける」を押したときに延長する時間 */
export const LENGTH_EXTENSION_MS = 2 * 60 * MIN;

const VOICE_THRESHOLD = 10 ** (-40 / 20); // -40 dBFS
const SAMPLE_RATE = 16000;
const FRAME = SAMPLE_RATE / 10; // 100ms
const MIN_VOICED_FRAMES = 10; // 合計1秒以上

/**
 * チャンクに声と思われる大きさの音が含まれるか。
 * 最小化中はタイマーが間引かれてリアルタイム計測では取りこぼすため、録音済みデータで判定する。
 */
export const hasVoice = async (blob: Blob): Promise<boolean> => {
  try {
    const ctx = new OfflineAudioContext(1, 1, SAMPLE_RATE);
    const samples = (await ctx.decodeAudioData(await blob.arrayBuffer())).getChannelData(0);
    let voiced = 0;
    for (let i = 0; i + FRAME <= samples.length; i += FRAME) {
      let sum = 0;
      for (let j = i; j < i + FRAME; j++) sum += samples[j] * samples[j];
      if (Math.sqrt(sum / FRAME) > VOICE_THRESHOLD && ++voiced >= MIN_VOICED_FRAMES) return true;
    }
    return false;
  } catch (e) {
    // 判定できないときは、会議中に止めてしまわないよう「声あり」とみなす
    console.warn('Voice detection failed:', e);
    return true;
  }
};

/** 確認が出ていることを知らせる短い音 */
export const beep = () => {
  try {
    const ctx = new AudioContext();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    gain.gain.value = 0.15;
    osc.connect(gain).connect(ctx.destination);
    osc.frequency.value = 880;
    osc.onended = () => { ctx.close(); };
    osc.start();
    osc.stop(ctx.currentTime + 0.4);
  } catch (e) {
    console.warn('Beep failed:', e);
  }
};
