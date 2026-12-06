package com.example.piphotos

import android.net.Uri
import androidx.media3.common.C
import androidx.media3.common.util.UnstableApi
import androidx.media3.datasource.BaseDataSource
import androidx.media3.datasource.DataSpec
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import java.io.IOException

@UnstableApi
internal class VaultMediaDataSource(
    private val client: OkHttpClient,
    private val token: String
) : BaseDataSource(true) {
    private var response: Response? = null
    private var stream: java.io.InputStream? = null
    private var remaining = C.LENGTH_UNSET.toLong()
    private var opened = false

    override fun open(dataSpec: DataSpec): Long {
        transferInitializing(dataSpec)
        val request = Request.Builder().url(dataSpec.uri.toString())
            .header("Authorization", "Bearer $token")
            .header("Accept-Encoding", "identity")
        if (dataSpec.position > 0 || dataSpec.length != C.LENGTH_UNSET.toLong()) {
            val end = if (dataSpec.length == C.LENGTH_UNSET.toLong()) "" else
                (dataSpec.position + dataSpec.length - 1).toString()
            request.header("Range", "bytes=${dataSpec.position}-$end")
        }
        val result = client.newCall(request.build()).execute()
        val body = result.body
        if (!result.isSuccessful || body == null || (dataSpec.position > 0 && result.code != 206)) {
            result.close()
            throw IOException("Vault could not stream this video (HTTP ${result.code}).")
        }
        response = result
        stream = body.byteStream()
        remaining = if (dataSpec.length == C.LENGTH_UNSET.toLong()) body.contentLength() else dataSpec.length
        opened = true
        transferStarted(dataSpec)
        return remaining
    }

    override fun read(buffer: ByteArray, offset: Int, length: Int): Int {
        if (length == 0) return 0
        if (remaining == 0L) return C.RESULT_END_OF_INPUT
        val requested = if (remaining < 0L) length else minOf(length.toLong(), remaining).toInt()
        val read = checkNotNull(stream).read(buffer, offset, requested)
        if (read > 0) {
            if (remaining >= 0L) remaining -= read
            bytesTransferred(read)
        }
        return read
    }

    override fun getUri(): Uri? = response?.request?.url?.toString()?.let(Uri::parse)

    override fun close() {
        try {
            response?.close()
        } finally {
            response = null
            stream = null
            if (opened) {
                opened = false
                transferEnded()
            }
        }
    }
}
