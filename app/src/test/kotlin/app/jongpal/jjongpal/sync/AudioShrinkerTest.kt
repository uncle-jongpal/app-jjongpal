package app.jongpal.jjongpal.sync

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class AudioShrinkerTest {
    @Test
    fun `3시간 20분 녹음은 목표 크기 안에 들어가는 비트레이트`() {
        val sec = 12036.0
        val bps = shrinkBitrate(sec)
        assertTrue(bps in 16_000..64_000)
        assertTrue(bps / 8.0 * sec < UPLOAD_SHRINK_OVER_BYTES)
    }

    @Test
    fun `짧은 녹음은 64kbps 상한, 아주 긴 녹음은 16kbps 하한`() {
        assertEquals(64_000, shrinkBitrate(600.0))
        assertEquals(16_000, shrinkBitrate(20 * 3600.0))
        assertEquals(32_000, shrinkBitrate(0.0))
    }

    @Test
    fun `스테레오는 평균내서 모노로, 모노는 그대로`() {
        assertArrayEquals(shortArrayOf(150, -50), downmixToMono(shortArrayOf(100, 200, -100, 0), 2))
        val mono = shortArrayOf(1, 2, 3)
        assertArrayEquals(mono, downmixToMono(mono, 1))
    }
}
