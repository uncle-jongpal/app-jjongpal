package app.jongpal.jjongpal.sync

import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaExtractor
import android.media.MediaFormat
import android.media.MediaMuxer
import timber.log.Timber
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder

// 2026-11-09: 업로드는 Cloudflare 무료 한도(요청 하나 100MB)를 넘으면 서버에 닿기도 전에 413 으로 막힌다
// (3시간 20분 회의 녹음 196MB 가 4번 실패). 이보다 큰 녹음은 모노·낮은 비트레이트로 다시 인코딩해서 올린다.
// 서버는 어차피 모노 16kHz 로 바꿔 받아쓰기하므로 받아쓰기 품질엔 영향이 없다. 폰 원본은 그대로 둔다.
internal const val UPLOAD_SHRINK_OVER_BYTES = 95L * 1024 * 1024
internal const val SHRINK_TARGET_BYTES = 90L * 1024 * 1024

/** 녹음 길이(초)로 목표 크기 안에 들어갈 비트레이트(bps). 16~64kbps 사이 (순수 함수, 단위 테스트 대상) */
internal fun shrinkBitrate(durationSec: Double): Int {
    if (durationSec <= 0.0) return 32_000
    val bps = (SHRINK_TARGET_BYTES * 8 / durationSec).toLong()
    return bps.coerceIn(16_000L, 64_000L).toInt()
}

/** 16비트 PCM(여러 채널 섞임)을 모노로 평균낸다 (순수 함수, 단위 테스트 대상) */
internal fun downmixToMono(pcm: ShortArray, channels: Int): ShortArray {
    if (channels <= 1) return pcm
    val frames = pcm.size / channels
    return ShortArray(frames) { f ->
        var sum = 0
        for (c in 0 until channels) sum += pcm[f * channels + c]
        (sum / channels).toShort()
    }
}

object AudioShrinker {
    private const val TIMEOUT_US = 10_000L
    private const val AAC = MediaFormat.MIMETYPE_AUDIO_AAC

    /**
     * src 를 AAC-LC 모노로 다시 인코딩해 dst(m4a)에 쓴다. 성공하면 true.
     * 실패하면 false(dst 는 지움) — 호출하는 쪽은 원본 그대로 올린다.
     */
    fun shrink(src: File, dst: File): Boolean {
        val extractor = MediaExtractor()
        var decoder: MediaCodec? = null
        var encoder: MediaCodec? = null
        var muxer: MediaMuxer? = null
        val t0 = System.currentTimeMillis()
        try {
            extractor.setDataSource(src.path)
            val track = (0 until extractor.trackCount).firstOrNull {
                extractor.getTrackFormat(it).getString(MediaFormat.KEY_MIME)?.startsWith("audio/") == true
            } ?: return false.also { Timber.w("shrink: 오디오 트랙 없음 %s", src.name) }
            extractor.selectTrack(track)
            val inFormat = extractor.getTrackFormat(track)
            val sampleRate = inFormat.getInteger(MediaFormat.KEY_SAMPLE_RATE)
            val durationUs = if (inFormat.containsKey(MediaFormat.KEY_DURATION)) inFormat.getLong(MediaFormat.KEY_DURATION) else 0L
            val bitrate = shrinkBitrate(durationUs / 1_000_000.0)

            decoder = MediaCodec.createDecoderByType(inFormat.getString(MediaFormat.KEY_MIME)!!).apply {
                configure(inFormat, null, null, 0)
                start()
            }
            val outFormat = MediaFormat.createAudioFormat(AAC, sampleRate, 1).apply {
                setInteger(MediaFormat.KEY_BIT_RATE, bitrate)
                setInteger(MediaFormat.KEY_AAC_PROFILE, MediaCodecInfo.CodecProfileLevel.AACObjectLC)
                setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 64 * 1024)
            }
            encoder = MediaCodec.createEncoderByType(AAC).apply {
                configure(outFormat, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
                start()
            }
            muxer = MediaMuxer(dst.path, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)

            val info = MediaCodec.BufferInfo()
            var channels = inFormat.getInteger(MediaFormat.KEY_CHANNEL_COUNT)
            var extractorDone = false
            var decoderDone = false
            var encoderEosQueued = false
            var muxTrack = -1
            var samplesQueued = 0L          // 인코더에 넣은 모노 샘플 수(시각 계산용)
            var pending: ShortArray? = null // 인코더 입력 칸이 모자라 남은 모노 PCM
            var pendingAt = 0

            while (true) {
                // 1) 원본 → 디코더
                if (!extractorDone) {
                    val i = decoder.dequeueInputBuffer(TIMEOUT_US)
                    if (i >= 0) {
                        val n = extractor.readSampleData(decoder.getInputBuffer(i)!!, 0)
                        if (n < 0) {
                            decoder.queueInputBuffer(i, 0, 0, 0, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
                            extractorDone = true
                        } else {
                            decoder.queueInputBuffer(i, 0, n, extractor.sampleTime, 0)
                            extractor.advance()
                        }
                    }
                }
                // 2) 디코더 → 모노 PCM (인코더에 다 넘긴 뒤에만 다음 조각을 꺼냄)
                if (pending == null && !decoderDone) {
                    val o = decoder.dequeueOutputBuffer(info, TIMEOUT_US)
                    if (o == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                        val f = decoder.outputFormat
                        channels = f.getInteger(MediaFormat.KEY_CHANNEL_COUNT)
                        if (f.containsKey(MediaFormat.KEY_PCM_ENCODING) &&
                            f.getInteger(MediaFormat.KEY_PCM_ENCODING) != android.media.AudioFormat.ENCODING_PCM_16BIT) {
                            Timber.w("shrink: 16비트 PCM 이 아님, 줄이기 포기")
                            return false
                        }
                    } else if (o >= 0) {
                        if (info.size > 0) {
                            val buf = decoder.getOutputBuffer(o)!!.order(ByteOrder.nativeOrder())
                            buf.position(info.offset).limit(info.offset + info.size)
                            val shorts = ShortArray(info.size / 2).also { buf.asShortBuffer().get(it) }
                            pending = downmixToMono(shorts, channels)
                            pendingAt = 0
                        }
                        decoder.releaseOutputBuffer(o, false)
                        if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) decoderDone = true
                    }
                }
                // 3) 모노 PCM → 인코더
                if (pending != null || (decoderDone && !encoderEosQueued)) {
                    val i = encoder.dequeueInputBuffer(TIMEOUT_US)
                    if (i >= 0) {
                        val ptsUs = samplesQueued * 1_000_000L / sampleRate
                        val p = pending
                        if (p != null) {
                            val inBuf: ByteBuffer = encoder.getInputBuffer(i)!!.order(ByteOrder.nativeOrder())
                            inBuf.clear()
                            val n = minOf(p.size - pendingAt, inBuf.remaining() / 2)
                            inBuf.asShortBuffer().put(p, pendingAt, n)
                            encoder.queueInputBuffer(i, 0, n * 2, ptsUs, 0)
                            samplesQueued += n
                            pendingAt += n
                            if (pendingAt >= p.size) pending = null
                        } else {
                            encoder.queueInputBuffer(i, 0, 0, ptsUs, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
                            encoderEosQueued = true
                        }
                    }
                }
                // 4) 인코더 → m4a
                val o = encoder.dequeueOutputBuffer(info, TIMEOUT_US)
                if (o == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                    muxTrack = muxer.addTrack(encoder.outputFormat)
                    muxer.start()
                } else if (o >= 0) {
                    val isConfig = info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG != 0
                    if (info.size > 0 && !isConfig && muxTrack >= 0) {
                        muxer.writeSampleData(muxTrack, encoder.getOutputBuffer(o)!!, info)
                    }
                    encoder.releaseOutputBuffer(o, false)
                    if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) break
                }
            }
            muxer.stop()
            muxer.release()
            muxer = null
            Timber.i("shrink: %s %.1fMB → %.1fMB (%dkbps 모노, %.0f초 걸림)", src.name,
                src.length() / 1048576.0, dst.length() / 1048576.0, bitrate / 1000,
                (System.currentTimeMillis() - t0) / 1000.0)
            return true
        } catch (e: Exception) {
            Timber.w(e, "shrink 실패 %s", src.name)
            return false
        } finally {
            try { decoder?.stop() } catch (_: Exception) {}
            try { decoder?.release() } catch (_: Exception) {}
            try { encoder?.stop() } catch (_: Exception) {}
            try { encoder?.release() } catch (_: Exception) {}
            try { muxer?.release() } catch (_: Exception) {}
            extractor.release()
        }
    }
}
