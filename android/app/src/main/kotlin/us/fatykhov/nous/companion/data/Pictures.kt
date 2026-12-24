package us.fatykhov.nous.companion.data

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.ImageDecoder
import android.graphics.drawable.AnimatedImageDrawable
import android.graphics.drawable.BitmapDrawable
import android.graphics.drawable.Drawable
import android.os.Build
import android.util.LruCache
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.io.File
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt
import kotlin.math.sqrt

/** The room a picture is read for, in pixels: never larger than it needs, whatever the file holds. */
data class Room(val width: Int, val height: Int, /** It covers the room instead of fitting into it. */ val cover: Boolean = false, /** At most so many pixels. */ val most: Long = 16_000_000) {
    fun scale(w: Int, h: Int): Double {
        val x = width / w.toDouble(); val y = height / h.toDouble()
        return min(if (cover) max(x, y) else min(x, y), sqrt(most / (w.toDouble() * h))).coerceAtMost(1.0)
    }
}

/** Pictures read from their copies, with the last few kept, so that scrolling back shows them at once. */
class Pictures {
    private val kept = object : LruCache<Pair<String, Room>, BitmapDrawable>(48_000_000) {
        override fun sizeOf(key: Pair<String, Room>, value: BitmapDrawable) = value.bitmap.allocationByteCount
    }

    fun kept(source: FileSource, room: Room): Drawable? = kept[source.key to room]

    /** Throws [FileTrouble]. One that another follows soon is not [keep]t: it would only push out what is scrolled back to. */
    suspend fun read(copies: FileCopies, source: FileSource, room: Room, keep: Boolean = true): Drawable = copies.use(source) { file ->
        val picture = withContext(Dispatchers.IO) { decode(file, room) } ?: throw FileTrouble(Trouble.NOT_HERE)
        if (keep && picture is BitmapDrawable) kept.put(source.key to room, picture)
        picture
    }

    fun clear() = kept.evictAll()

    private fun decode(file: File, room: Room): Drawable? = try {
        if (Build.VERSION.SDK_INT >= 28) ImageDecoder.decodeDrawable(ImageDecoder.createSource(file)) { decoder, info, _ ->
            val w = info.size.width; val h = info.size.height
            val scale = (if (info.isAnimated) room.copy(most = min(room.most, MOVING)) else room).scale(w, h)
            if (scale < 1) decoder.setTargetSize(max(1, (w * scale).roundToInt()), max(1, (h * scale).roundToInt()))
        }.takeIf { it is BitmapDrawable || it is AnimatedImageDrawable } else {   // a PNG made to be stretched is neither
            // shortcut: Android 8 shows a photo as it was stored, turned by the camera or not. Read its orientation if anybody uses that version.
            val size = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeFile(file.path, size)
            val scale = room.scale(size.outWidth, size.outHeight)
            val bitmap: Bitmap? = BitmapFactory.decodeFile(file.path, BitmapFactory.Options().apply { inSampleSize = Integer.highestOneBit(max(1, (1 / scale).toInt())) })
            @Suppress("DEPRECATION") bitmap?.let(::BitmapDrawable)
        }
    } catch (_: Exception) { null } catch (_: OutOfMemoryError) { null }

    private companion object {
        /** Of a moving picture each frame is drawn anew. */
        const val MOVING = 1_500_000L
    }
}
