package com.example.piphotos

import android.content.ContentValues
import android.os.Build
import android.os.Bundle
import android.provider.MediaStore
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.ImageView
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AlertDialog
import coil.ImageLoader
import coil.load
import coil.request.CachePolicy
import kotlinx.coroutines.Job
import kotlinx.coroutines.isActive
import com.example.piphotos.net.HttpException
import com.example.piphotos.net.VaultFolder
import com.example.piphotos.sync.ConnectionStateMonitor
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import androidx.recyclerview.widget.DiffUtil
import androidx.recyclerview.widget.GridLayoutManager
import androidx.recyclerview.widget.ListAdapter
import androidx.recyclerview.widget.RecyclerView
import com.example.piphotos.databinding.ActivityServerFilesBinding
import com.example.piphotos.net.FileInfo
import com.example.piphotos.net.PiHttpClient
import com.example.piphotos.sync.QuotaStateManager
import com.example.piphotos.sync.SyncNodePreferences
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

import androidx.activity.enableEdgeToEdge

class ServerFilesActivity : AppCompatActivity() {

    private lateinit var binding: ActivityServerFilesBinding
    private val client by lazy { PiHttpClient.getInstance(this) }
    private val adapter = VaultAdapter()
    private val folders = linkedMapOf<String, VaultFolder>()
    private val files = linkedMapOf<Long, FileInfo>()
    private var openFolder: String? = null
    private var thisPhoneOnly = false
    private var supportsThumbnails = false
    private var offset = 0
    private var hasMore = false
    private var loadJob: Job? = null
    private var thumbnailLoader: ImageLoader? = null
    private var mediaViewer: android.app.Dialog? = null
    private var viewerPlayer: androidx.media3.exoplayer.ExoPlayer? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        ThemeManager.applyTheme(this)
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        binding = ActivityServerFilesBinding.inflate(layoutInflater)
        setContentView(binding.root)
        WindowInsetsHelper.applyEdgeToEdge(this, binding.serverFilesRoot, binding.statusBarSpacer,
            binding.topBar, extraTopDp = 0)

        val back = object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (openFolder == null) finish()
                else {
                    openFolder = null
                    load(reset = true)
                }
            }
        }
        onBackPressedDispatcher.addCallback(this, back)
        binding.btnBack.setOnClickListener { back.handleOnBackPressed() }
        binding.btnRefresh.setOnClickListener { load(reset = true) }
        binding.btnDeviceFilter.setOnClickListener {
            thisPhoneOnly = !thisPhoneOnly
            load(reset = true)
        }
        binding.btnMoreFiles.setOnClickListener { load(reset = false) }
        binding.rvServerFiles.layoutManager = GridLayoutManager(this, 2)
        binding.rvServerFiles.adapter = adapter
        load(reset = true)
    }

    private fun load(reset: Boolean) {
        if (!reset && loadJob?.isActive == true) return
        loadJob?.cancel()
        val folder = openFolder
        if (reset) {
            offset = 0
            hasMore = false
            folders.clear()
            files.clear()
            adapter.submitList(emptyList())
        }
        val node = SyncNodePreferences.getPairedNode(this)
        val device = node?.deviceId?.takeIf { thisPhoneOnly && it.isNotBlank() }
        binding.tvTitle.text = folder?.ifBlank { "Other" } ?: "Vault folders"
        binding.tvFoldersSummary.text = if (device == null) "Backups from all your devices" else "Backups from this phone"
        binding.btnDeviceFilter.text = if (device == null) "All devices" else "This phone"
        binding.btnDeviceFilter.visibility = if (node?.deviceId.isNullOrBlank()) View.GONE else View.VISIBLE
        binding.tvEmptyState.visibility = View.GONE
        binding.btnMoreFiles.visibility = View.GONE
        binding.progressBar.visibility = View.VISIBLE
        (binding.rvServerFiles.layoutManager as GridLayoutManager).spanCount = if (folder == null) 2 else 3
        if (node == null || node.authToken.isBlank()) {
            showMessage("Pair with a vault to view your backups.")
            return
        }
        loadJob = lifecycleScope.launch {
            var activeNode = node
            var result = loadPage(node, folder, device, reset)
            if (!isActive) return@launch
            val originalError = result.exceptionOrNull()
            val connection = ConnectionStateMonitor.getInstance(this@ServerFilesActivity)
            if (originalError is java.io.IOException && originalError !is HttpException) {
                connection.checkNow()
                val updated = SyncNodePreferences.getPairedNode(this@ServerFilesActivity)
                if (updated != null && updated.authToken == node.authToken && updated.endpointUrl != node.endpointUrl) {
                    activeNode = updated
                    result = loadPage(updated, folder, device, reset)
                }
            }
            if (!isActive || SyncNodePreferences.getAuthToken(this@ServerFilesActivity) != node.authToken) return@launch
            binding.progressBar.visibility = View.GONE
            result.onSuccess {
                connection.reportSuccess(activeNode)
                val tiles = if (folder == null) folders.values.sortedBy { it.name.lowercase() }.map { Tile.Folder(it, countsPartial = !supportsThumbnails && hasMore) }
                    else files.values.map { Tile.Media(it) }
                adapter.submitList(tiles)
                binding.btnMoreFiles.visibility = if (hasMore) View.VISIBLE else View.GONE
                if (tiles.isEmpty()) showMessage(
                    if (device != null) "Nothing backed up under this pairing. Try All devices."
                    else "There are no backed-up files here yet."
                )
            }.onFailure { error ->
                val failure = error as? HttpException
                showMessage(when {
                    failure?.code == 401 -> "Pair this phone again to view your backups."
                    failure?.code == 403 -> "The vault denied access to these files."
                    failure?.reason in setOf("storage_offline", "storage_unavailable") -> "Reconnect the backup drive, then refresh."
                    else -> "Could not load your backups. Tap refresh to try again."
                })
                binding.btnMoreFiles.visibility = if (hasMore) View.VISIBLE else View.GONE
            }
        }
    }

    private suspend fun loadPage(node: com.example.piphotos.sync.PairedNode, folder: String?, device: String?, reset: Boolean): Result<Unit> {
        val fingerprint = node.tlsFingerprint.ifBlank { null }
        if (folder == null && reset) {
            val result = client.listVaultFolders(node.endpointUrl, node.authToken, fingerprint, device)
            if (!kotlin.coroutines.coroutineContext.isActive) return result.map { }
            if (result.isSuccess) {
                supportsThumbnails = true
                result.getOrThrow().forEach { folders[it.name] = it }
                return Result.success(Unit)
            }
            if ((result.exceptionOrNull() as? HttpException)?.code != 404) return result.map { }
            supportsThumbnails = false
        }
        return client.listFiles(node.endpointUrl, node.authToken, device, folder, PAGE_SIZE, offset, fingerprint)
            .map { page ->
                if (!kotlin.coroutines.coroutineContext.isActive) return@map
                offset += page.size
                hasMore = page.size == PAGE_SIZE
                for (file in page) {
                    if (folder != null && file.folder != folder) continue
                    if (files.put(file.id, file) == null && folder == null) {
                        val count = (folders[file.folder]?.itemCount ?: 0) + 1
                        folders[file.folder] = VaultFolder(file.folder, count, 0L)
                    }
                }
            }
    }

    private fun showMessage(message: String) {
        binding.progressBar.visibility = View.GONE
        binding.tvEmptyState.text = message
        binding.tvEmptyState.visibility = View.VISIBLE
    }

    private fun FileInfo.isVideo(): Boolean =
        relativePath.substringAfterLast('.').lowercase() in VIDEO_EXTENSIONS

    private fun bindThumbnail(view: ImageView, fileId: Long, fallback: Int) {
        val node = SyncNodePreferences.getPairedNode(this)
        if (node == null || !supportsThumbnails || fileId <= 0L || node.tlsFingerprint.isBlank()) {
            view.load(fallback)
            return
        }
        val loader = thumbnailLoader ?: ImageLoader.Builder(this)
            .okHttpClient { client.buildClient(node.tlsFingerprint).first.newBuilder().followRedirects(false).build() }
            .build().also { thumbnailLoader = it }
        view.load("${node.endpointUrl}/api/v1/files/$fileId/thumbnail", loader) {
            addHeader("Authorization", "Bearer ${node.authToken}")
            placeholder(fallback)
            error(fallback)
            diskCachePolicy(CachePolicy.DISABLED)
        }
    }

    @androidx.annotation.OptIn(androidx.media3.common.util.UnstableApi::class)
    private fun openFile(file: FileInfo) {
        val node = SyncNodePreferences.getPairedNode(this) ?: return
        if (node.tlsFingerprint.isBlank()) {
            showMessage("Pair with a trusted vault to preview media.")
            return
        }
        val entries = files.values.toList()
        val page = entries.indexOfFirst { it.id == file.id }
        if (page < 0) return
        val transport = client.buildClient(node.tlsFingerprint).first.newBuilder().followRedirects(false).build()
        val loader = ImageLoader.Builder(this).okHttpClient { transport }.build()
        val viewer = android.app.Dialog(this, android.R.style.Theme_Material_NoActionBar_Fullscreen)
        val pager = androidx.viewpager2.widget.ViewPager2(this)
        val root = android.widget.LinearLayout(this).apply { orientation = android.widget.LinearLayout.VERTICAL }
        val toolbar = androidx.appcompat.widget.Toolbar(this).apply {
            setTitleTextColor(android.graphics.Color.WHITE)
            navigationIcon = androidx.appcompat.content.res.AppCompatResources.getDrawable(context, androidx.appcompat.R.drawable.abc_ic_ab_back_material)
                ?.mutate()?.apply { setTint(android.graphics.Color.WHITE) }
            setNavigationContentDescription("Back to folder")
            setNavigationOnClickListener { viewer.dismiss() }
            menu.add("Download").setOnMenuItemClickListener {
                downloadFile(entries[pager.currentItem])
                true
            }
        }
        root.addView(toolbar)
        root.addView(pager, android.widget.LinearLayout.LayoutParams(-1, 0, 1f))
        viewer.setContentView(root)

        val player = androidx.media3.exoplayer.ExoPlayer.Builder(this)
            .setMediaSourceFactory(androidx.media3.exoplayer.source.DefaultMediaSourceFactory(
                androidx.media3.datasource.DataSource.Factory { VaultMediaDataSource(transport, node.authToken) }
            )).build()
        viewerPlayer = player
        val pages = VaultViewerAdapter(entries, node, loader)
        pager.adapter = pages
        pager.setCurrentItem(page, false)
        val pageChanges = object : androidx.viewpager2.widget.ViewPager2.OnPageChangeCallback() {
            override fun onPageSelected(position: Int) {
                val selected = entries[position]
                toolbar.title = selected.relativePath
                player.stop()
                if (selected.isVideo()) {
                    player.setMediaItem(androidx.media3.common.MediaItem.fromUri(contentUrl(node, selected)))
                    player.prepare()
                }
                pages.select(position, player)
            }
        }
        pager.registerOnPageChangeCallback(pageChanges)
        viewer.setOnDismissListener {
            pager.unregisterOnPageChangeCallback(pageChanges)
            player.release()
            loader.shutdown()
            mediaViewer = null
            viewerPlayer = null
        }
        mediaViewer = viewer
        viewer.show()
        pageChanges.onPageSelected(page)
    }

    private fun contentUrl(node: com.example.piphotos.sync.PairedNode, file: FileInfo) =
        "${node.endpointUrl}/api/v1/files/${file.id}/content"

    @androidx.annotation.OptIn(androidx.media3.common.util.UnstableApi::class)
    private inner class VaultViewerAdapter(
        entries: List<FileInfo>,
        node: com.example.piphotos.sync.PairedNode,
        loader: ImageLoader
    ) : RecyclerView.Adapter<VaultPage>() {
        private val entries = entries
        private val node = node
        private val loader = loader
        private var selected = -1
        private var selectedPlayer: androidx.media3.exoplayer.ExoPlayer? = null

        fun select(position: Int, player: androidx.media3.exoplayer.ExoPlayer) {
            val previous = selected
            selected = position
            selectedPlayer = player
            if (previous >= 0 && previous != position) notifyItemChanged(previous)
            notifyItemChanged(position)
        }

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VaultPage = VaultPage(
            android.widget.FrameLayout(parent.context).apply {
                layoutParams = ViewGroup.LayoutParams(-1, -1)
                setBackgroundColor(android.graphics.Color.BLACK)
            }
        )

        override fun onBindViewHolder(holder: VaultPage, position: Int) {
            val entry = entries[position]
            val video = entry.isVideo()
            holder.video.visibility = if (video) View.VISIBLE else View.GONE
            holder.photo.visibility = if (video) View.GONE else View.VISIBLE
            holder.video.player = if (video && position == selected) selectedPlayer else null
            if (!video) holder.photo.load(contentUrl(node, entry), loader) {
                addHeader("Authorization", "Bearer ${node.authToken}")
                diskCachePolicy(CachePolicy.DISABLED)
                error(R.drawable.ic_nav_photos)
            }
        }

        override fun onViewRecycled(holder: VaultPage) {
            holder.video.player = null
            holder.photo.resetZoom()
            super.onViewRecycled(holder)
        }

        override fun getItemCount(): Int = entries.size
    }

    private class VaultPage(root: android.widget.FrameLayout) : RecyclerView.ViewHolder(root) {
        val photo = ZoomableImageView(root.context)
        val video = androidx.media3.ui.PlayerView(root.context)
        init {
            root.addView(photo, android.widget.FrameLayout.LayoutParams(-1, -1))
            root.addView(video, android.widget.FrameLayout.LayoutParams(-1, -1))
        }
    }

    override fun onStop() {
        viewerPlayer?.pause()
        super.onStop()
    }

    override fun onDestroy() {
        mediaViewer?.dismiss()
        thumbnailLoader?.shutdown()
        super.onDestroy()
    }

    private fun downloadFile(file: FileInfo) {
        val serverUrl = SyncNodePreferences.getServerUrl(this) ?: return
        val authToken = SyncNodePreferences.getAuthToken(this) ?: return
        val fp = SyncNodePreferences.getTlsFingerprint(this)

        Toast.makeText(this, "Downloading ${file.relativePath}...", Toast.LENGTH_SHORT).show()

        lifecycleScope.launch(Dispatchers.IO) {
            try {
                val extension = file.relativePath.substringAfterLast('.', "").lowercase()
                val isVideo = file.isVideo()
                val mime = android.webkit.MimeTypeMap.getSingleton().getMimeTypeFromExtension(extension)
                    ?: if (isVideo) "video/mp4" else "image/jpeg"

                val contentValues = ContentValues().apply {
                    put(MediaStore.MediaColumns.DISPLAY_NAME, file.relativePath)
                    put(MediaStore.MediaColumns.MIME_TYPE, mime)
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        put(MediaStore.MediaColumns.RELATIVE_PATH, "Pictures/PiPhotos")
                        put(MediaStore.MediaColumns.IS_PENDING, 1)
                    }
                }

                val collectionUri = if (isVideo) {
                    MediaStore.Video.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
                } else {
                    MediaStore.Images.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
                }

                val itemUri = contentResolver.insert(collectionUri, contentValues)
                    ?: throw java.io.IOException("Failed to create MediaStore entry")

                try {
                    val result = contentResolver.openOutputStream(itemUri)?.use { out ->
                        client.downloadFileContent(serverUrl, authToken, file.id, fp, out)
                    } ?: Result.failure(java.io.IOException("Cannot open output stream"))

                    if (result.isFailure) throw result.exceptionOrNull() ?: java.io.IOException("Download failed")

                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        contentValues.clear()
                        contentValues.put(MediaStore.MediaColumns.IS_PENDING, 0)
                        contentResolver.update(itemUri, contentValues, null, null)
                    }

                    withContext(Dispatchers.Main) {
                        Toast.makeText(
                            this@ServerFilesActivity,
                            "Saved ${file.relativePath} to Pictures/PiPhotos",
                            Toast.LENGTH_SHORT
                        ).show()
                    }
                } catch (e: Exception) {
                    contentResolver.delete(itemUri, null, null)
                    throw e
                }
            } catch (e: Exception) {
                withContext(Dispatchers.Main) {
                    Toast.makeText(this@ServerFilesActivity, "Download error: ${e.message}", Toast.LENGTH_SHORT).show()
                }
            }
        }
    }

    private sealed interface Tile {
        data class Folder(val info: VaultFolder, val countsPartial: Boolean) : Tile
        data class Media(val info: FileInfo) : Tile
    }

    private inner class VaultAdapter : ListAdapter<Tile, VaultHolder>(object : DiffUtil.ItemCallback<Tile>() {
        override fun areItemsTheSame(old: Tile, new: Tile): Boolean = when {
            old is Tile.Folder && new is Tile.Folder -> old.info.name == new.info.name
            old is Tile.Media && new is Tile.Media -> old.info.id == new.info.id
            else -> false
        }

        override fun areContentsTheSame(old: Tile, new: Tile): Boolean = old == new
    }) {
        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VaultHolder =
            VaultHolder(com.example.piphotos.databinding.ItemServerFileBinding.inflate(LayoutInflater.from(parent.context), parent, false))

        override fun onBindViewHolder(holder: VaultHolder, position: Int) = holder.bind(getItem(position))
    }

    private inner class VaultHolder(private val item: com.example.piphotos.databinding.ItemServerFileBinding) : RecyclerView.ViewHolder(item.root) {
        fun bind(tile: Tile) {
            when (tile) {
                is Tile.Folder -> {
                    item.tvFileName.text = tile.info.name.ifBlank { "Other" }
                    val count = tile.info.itemCount
                    item.tvFileDetails.text = if (tile.countsPartial) {
                        "$count+ items"
                    } else if (count == 1) "1 item" else "$count items"
                    bindThumbnail(item.ivFileType, tile.info.coverFileId, R.drawable.ic_nav_folders)
                    item.root.setOnClickListener { openFolder = tile.info.name; load(reset = true) }
                }
                is Tile.Media -> {
                    val file = tile.info
                    val video = file.isVideo()
                    item.tvFileName.text = file.relativePath
                    item.tvFileDetails.text = QuotaStateManager.formatBytes(file.size)
                    bindThumbnail(item.ivFileType, if (video) 0L else file.id,
                        if (video) R.drawable.ic_video_cam else R.drawable.ic_nav_photos)
                    item.root.setOnClickListener { openFile(file) }
                }
            }
        }
    }

    private companion object {
        const val PAGE_SIZE = 100
        val VIDEO_EXTENSIONS = setOf("mp4", "mov", "m4v", "webm", "mkv", "3gp")
    }
}
