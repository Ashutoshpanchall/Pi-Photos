package com.example.piphotos.sync

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.util.Log
import androidx.room.InvalidationTracker
import com.example.piphotos.BackupPreferences
import com.example.piphotos.db.AppDatabase
import com.example.piphotos.db.BackupHistoryEntity
import com.example.piphotos.db.SyncLedgerEntity
import com.example.piphotos.db.SyncLedgerSummary
import com.example.piphotos.media.LocalMediaIndex
import com.example.piphotos.media.LocalMediaItem
import com.example.piphotos.net.HttpException
import com.example.piphotos.net.OffsetMismatchException
import com.example.piphotos.net.PiHttpClient
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.withContext

data class SyncLedgerState(
    val totalCount: Int = 0,
    val doneCount: Int = 0,
    val pendingCount: Int = 0,
    val hashingCount: Int = 0,
    val uploadingCount: Int = 0,
    val failedCount: Int = 0,
    val isSyncing: Boolean = false,
    val currentFileName: String? = null,
    val currentFileIndex: Int = 0,
    val speedBytesPerSec: Long = 0L,
    val etaSeconds: Long = -1L,
    val lastProgressAt: Long = 0L,
    val lastError: String? = null,
    val backupShortfall: QuotaStateManager.BackupShortfall? = null,
    val skippedCellularCount: Int = 0,
    val skippedCellularExplanation: String? = null
) {
    val isAllBackedUp: Boolean get() = totalCount > 0 && doneCount >= totalCount
    val percentComplete: Int get() = if (totalCount > 0) ((doneCount.toDouble() / totalCount.toDouble()) * 100).toInt().coerceIn(0, 100) else 0
}

sealed class SyncOutcome {
    data class Success(val uploadedCount: Int, val skippedCount: Int, val skippedCellularCount: Int = 0) : SyncOutcome()
    data class Interrupted(val error: SyncError) : SyncOutcome()
    object Cancelled : SyncOutcome()
}

class SyncRepository private constructor(
    private val context: Context,
    private val httpClient: PiHttpClient = PiHttpClient.getInstance(context)
) {
    private val db = AppDatabase.getInstance(context)
    private val ledgerDao = db.syncLedgerDao()
    private val historyDao = db.backupHistoryDao()
    private val connection = ConnectionStateMonitor.getInstance(context)
    private val ledgerPreferences = context.getSharedPreferences("backup_ledger", Context.MODE_PRIVATE)

    private fun ledgerMatchesPairing(): Boolean {
        val node = SyncNodePreferences.getPairedNode(context) ?: return false
        return ledgerPreferences.getString("destination", null) == SyncNodePreferences.backupDestinationKey(node)
    }
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    private val _syncState = MutableStateFlow(SyncLedgerState())
    val syncState: StateFlow<SyncLedgerState> = _syncState.asStateFlow()

    private val _backedUpMediaIds = MutableStateFlow<Set<Long>>(emptySet())
    val backedUpMediaIds: StateFlow<Set<Long>> = _backedUpMediaIds.asStateFlow()

    private val syncMutex = Mutex()

    private val _quotaState = MutableStateFlow(
        QuotaState(
            status = QuotaStateManager.computeStatus(
                SyncNodePreferences.getUsedBytes(context),
                SyncNodePreferences.getQuotaBytes(context)
            ),
            usedBytes = SyncNodePreferences.getUsedBytes(context),
            quotaBytes = SyncNodePreferences.getQuotaBytes(context),
            freeBytes = if (SyncNodePreferences.getQuotaBytes(context) > 0) {
                (SyncNodePreferences.getQuotaBytes(context) - SyncNodePreferences.getUsedBytes(context)).coerceAtLeast(0L)
            } else 0L,
            lastRefreshedAt = SyncNodePreferences.getLastSeenTimestamp(context)
        )
    )
    val quotaState: StateFlow<QuotaState> = _quotaState.asStateFlow()

    private var fullBackoffIndex = 0
    private val fullBackoffIntervals = listOf(5 * 60 * 1000L, 15 * 60 * 1000L, 60 * 60 * 1000L)
    private var lastFullCheckMs = 0L

    fun canCheckServerWhileFull(): Boolean {
        if (!_quotaState.value.isFullOrExceeded) return true
        val interval = fullBackoffIntervals[fullBackoffIndex.coerceIn(0, fullBackoffIntervals.size - 1)]
        val now = System.currentTimeMillis()
        if (now - lastFullCheckMs >= interval) {
            lastFullCheckMs = now
            fullBackoffIndex = (fullBackoffIndex + 1).coerceAtMost(fullBackoffIntervals.size - 1)
            return true
        }
        return false
    }

    fun resetFullBackoff() {
        fullBackoffIndex = 0
        lastFullCheckMs = 0L
    }

    init {
        scope.launch {
            refreshSummary()
        }
        db.invalidationTracker.addObserver(object : InvalidationTracker.Observer(arrayOf("sync_ledger")) {
            override fun onInvalidated(tables: Set<String>) {
                scope.launch {
                    refreshSummary()
                }
            }
        })
    }

    private fun refreshSummary() {
        if (!ledgerMatchesPairing()) {
            _backedUpMediaIds.value = emptySet()
            updateStateFromSummary(SyncLedgerSummary(0, 0, 0, 0, 0, 0, 0L, 0L))
            return
        }
        val summary = ledgerDao.summary
        updateStateFromSummary(summary)
        val doneIds = ledgerDao.doneMediaIds.toSet()
        _backedUpMediaIds.value = doneIds
    }

    private fun updateStateFromSummary(summary: SyncLedgerSummary?) {
        if (summary == null) return
        val current = _syncState.value
        _syncState.value = current.copy(
            totalCount = summary.totalCount,
            doneCount = summary.doneCount,
            pendingCount = summary.pendingCount,
            hashingCount = summary.hashingCount,
            uploadingCount = summary.uploadingCount,
            failedCount = summary.failedCount
        )
    }

    suspend fun syncAll(
        pairedNode: PairedNode,
        isCancelled: () -> Boolean,
        onProgressUpdate: (current: Int, total: Int, name: String) -> Unit
    ): SyncOutcome = withContext(Dispatchers.IO) {
        if (!syncMutex.tryLock()) {
            Log.d("SyncRepository", "Sync already in progress; yielding concurrent execution.")
            return@withContext SyncOutcome.Success(uploadedCount = 0, skippedCount = 0, skippedCellularCount = 0)
        }
        try {
            if (isCancelled()) return@withContext SyncOutcome.Cancelled
            val destination = SyncNodePreferences.backupDestinationKey(pairedNode)
            val historyDestination = destination.substringBeforeLast('|')
            val previous = ledgerPreferences.getString("destination", null)
            val importPrevious = previous != null && previous != ledgerPreferences.getString("history_imported", null)
            if (importPrevious || previous != destination) {
                db.runInTransaction {
                    if (importPrevious) historyDao.importCompletedLedger(previous.substringBeforeLast('|'))
                    if (previous != destination) ledgerDao.resetForDestination()
                }
                ledgerPreferences.edit()
                    .putString("destination", destination)
                    .putString("history_imported", destination)
                    .apply()
                refreshSummary()
            }
            _syncState.value = _syncState.value.copy(
                isSyncing = true,
                lastError = null,
                backupShortfall = null,
                skippedCellularCount = 0,
                skippedCellularExplanation = null
            )

        val initialQuota = refreshQuotaState()
        when (initialQuota.status) {
            is QuotaStatus.AccountDisabled -> {
                val reason = initialQuota.errorMessage ?: "Your account has been turned off by the vault owner."
                _syncState.value = _syncState.value.copy(lastError = reason)
                return@withContext SyncOutcome.Interrupted(SyncError.Auth(reason))
            }
            is QuotaStatus.DeviceRevoked -> {
                val reason = initialQuota.errorMessage ?: "This device has been removed from the server."
                _syncState.value = _syncState.value.copy(lastError = reason)
                return@withContext SyncOutcome.Interrupted(SyncError.Auth(reason))
            }
            else -> { /* proceed with sync */ }
        }

        // 1. Gather monitored local media items
            val allLocalItems = LocalMediaIndex.getInstance(context).getAllItems()
            val filteredItems = filterMonitoredItems(allLocalItems)

            if (filteredItems.isEmpty()) {
                return@withContext SyncOutcome.Success(uploadedCount = 0, skippedCount = 0)
            }

            // 2. Reconcile with Room ledger (insert new, reset modified generations)
            reconcileLedgerWithMedia(filteredItems)

            // Fast O(1) media item lookup
            val mediaItemMap = filteredItems.associateBy { it.id }

            // Cache initial summary in memory to avoid querying Room during streaming
            val initialSummary = ledgerDao.summary
            var currentUploadedBytes = initialSummary.uploadedBytes
            val totalLibraryBytes = initialSummary.totalBytes

            // Get pending or failed items
            ledgerDao.recoverInterruptedItems()
            val isCellular = isCellularNetwork(context)
            val candidates = ledgerDao.getQueueItems(Int.MAX_VALUE)
            val deferred = candidates.mapNotNull { mediaItemMap[it.mediaId] }
                .filter { shouldSkipItemForCellular(it.isVideo, isCellular) }
            val deferredIds = deferred.mapTo(hashSetOf()) { it.id }
            val pendingItems = candidates.filter { it.mediaId !in deferredIds }
            val totalItemsToSync = pendingItems.size

            if (pendingItems.isEmpty()) {
                if (deferred.isNotEmpty()) _syncState.value = _syncState.value.copy(
                    skippedCellularCount = deferred.size,
                    skippedCellularExplanation = "${deferred.size} items waiting for Wi-Fi"
                )
                return@withContext SyncOutcome.Success(uploadedCount = 0, skippedCount = 0, skippedCellularCount = deferred.size)
            }

            var deferredUpload = false
            var uploadedCount = 0
            var skippedCount = 0
            val skippedCellularCount = deferred.size
            val skippedCellularVideos = deferred.count { it.isVideo }
            val skippedCellularPhotos = deferred.size - skippedCellularVideos
            var totalProcessed = 0
            var sessionBytesTransferred = 0L
            val sessionStartTimeMs = System.currentTimeMillis()
            fun activeEndpoint() = SyncNodePreferences.getServerUrl(context) ?: pairedNode.endpointUrl

            // 3. Process in batches of 25: lazy hash -> batch check -> upload remaining
            val batches = pendingItems.chunked(25)

            for (batch in batches) {
                if (isCancelled()) return@withContext SyncOutcome.Cancelled

                // 3a. Lazy hash unhashed items in this batch
                for (item in batch) {
                    if (isCancelled()) return@withContext SyncOutcome.Cancelled
                    val mediaItem = mediaItemMap[item.mediaId] ?: continue
                    if (item.sha256.isNullOrEmpty()) {
                        ledgerDao.updateStatus(item.mediaId, "HASHING", null)
                        val hash = MediaHashCalculator.computeSha256(context, mediaItem.contentUri)
                        if (hash != null) {
                            ledgerDao.updateHash(item.mediaId, hash, mediaItem.generationModified, "PENDING")
                            item.sha256 = hash
                        } else {
                            recordFailure(historyDestination, item.mediaId, "Could not read this file to back it up.", 1)
                        }
                    }
                }

                // 3b. Batch check upload state against server (POST /api/v1/upload/check)
                val hashesToCheck = batch.mapNotNull { it.sha256 }
                if (hashesToCheck.isNotEmpty()) {
                    val checkResult = httpClient.checkUpload(
                        endpointUrl = activeEndpoint(),
                        authToken = pairedNode.authToken,
                        hashes = hashesToCheck,
                        expectedFingerprint = pairedNode.tlsFingerprint.ifEmpty { null }
                    )

                    if (checkResult.isSuccess) {
                        val checkData = checkResult.getOrThrow()
                        for (item in batch) {
                            val hash = item.sha256 ?: continue
                            if (checkData.existing.contains(hash)) {
                                recordCompletion(historyDestination, item.mediaId, "ALREADY_ON_VAULT")
                                skippedCount++
                                totalProcessed++
                                currentUploadedBytes += item.size
                                val mediaItem = mediaItemMap[item.mediaId]
                                val filename = sanitizeFilename(mediaItem?.displayName, mediaItem?.mimeType, mediaItem?.isVideo == true, item.mediaId)
                                onProgressUpdate(totalProcessed, totalItemsToSync, filename)
                            } else {
                                val offset = checkData.partial[hash] ?: 0L
                                ledgerDao.updatePartOffset(item.mediaId, offset)
                                item.partOffset = offset
                            }
                        }
                    } else {
                        val checkError = checkResult.exceptionOrNull()
                        return@withContext SyncOutcome.Interrupted(SyncError.fromThrowable(checkNotNull(checkError)))
                    }
                }

            }

            val ready = ledgerDao.getQueueItems(Int.MAX_VALUE).filter { it.mediaId !in deferredIds && !it.sha256.isNullOrBlank() }
            if (ready.isNotEmpty()) {
                val capacity = refreshQuotaState(force = true)
                when {
                    capacity.isStale || capacity.lastRefreshedAt == 0L -> return@withContext SyncOutcome.Interrupted(
                        SyncError.Unreachable("Could not verify available backup space.")
                    )
                    capacity.status is QuotaStatus.AccountDisabled || capacity.status is QuotaStatus.DeviceRevoked ->
                        return@withContext SyncOutcome.Interrupted(SyncError.Auth(capacity.errorMessage ?: "Vault access denied."))
                }
                val unique = ready.groupBy { it.sha256 }.values.map { duplicates -> duplicates.maxBy { it.partOffset } }
                val shortfall = QuotaStateManager.backupShortfall(capacity, unique.sumOf { it.size },
                    unique.sumOf { (it.size - it.partOffset).coerceAtLeast(0L) })
                if (shortfall != null) {
                    val message = "Backup needs ${QuotaStateManager.formatBytes(shortfall.needed)}. ${shortfall.limit} has ${QuotaStateManager.formatBytes(shortfall.available)} available."
                    ledgerDao.pauseAllActiveForQuota(message)
                    _syncState.value = _syncState.value.copy(backupShortfall = shortfall, lastError = message)
                    return@withContext SyncOutcome.Interrupted(SyncError.QuotaExceeded(message))
                }
            }

            val confirmedThisRun = hashSetOf<String>()
            for (batchItem in ready) {
                if (isCancelled()) return@withContext SyncOutcome.Cancelled

                val freshEntity = ledgerDao.getByMediaId(batchItem.mediaId) ?: continue
                if (freshEntity.status == "DONE" || freshEntity.sha256.isNullOrEmpty()) {
                    continue
                }

                val mediaItem = mediaItemMap[freshEntity.mediaId] ?: continue

                val hash = freshEntity.sha256 ?: continue
                if (hash in confirmedThisRun) {
                    recordCompletion(historyDestination, freshEntity.mediaId, "ALREADY_ON_VAULT")
                    skippedCount++
                    continue
                }

                val filename = sanitizeFilename(mediaItem.displayName, mediaItem.mimeType, mediaItem.isVideo, mediaItem.id)
                val folder = mediaItem.bucketName.ifEmpty { "Default" }
                val dateTakenEpoch = if (mediaItem.dateTakenMs > 0) mediaItem.dateTakenMs / 1000L else mediaItem.dateModifiedSec

                totalProcessed++
                _syncState.value = _syncState.value.copy(
                    currentFileName = filename,
                    currentFileIndex = totalProcessed,
                    lastProgressAt = 0L,
                    speedBytesPerSec = 0L,
                    etaSeconds = -1L
                )
                onProgressUpdate(totalProcessed, totalItemsToSync, filename)

                ledgerDao.updateStatus(freshEntity.mediaId, "UPLOADING", null)

                var fileOffset = freshEntity.partOffset
                var uploadSuccess = false
                var currentAttempt = freshEntity.attempts
                var offsetMismatchRetries = 0
                var lastWriteMs = System.currentTimeMillis()
                var bytesSinceLastWrite = 0L
                var lastPersistedOffset = fileOffset

                while (!uploadSuccess && currentAttempt < 5) {
                    if (isCancelled()) return@withContext SyncOutcome.Cancelled

                    val uploadResult = httpClient.uploadStreaming(
                        endpointUrl = activeEndpoint(),
                        authToken = pairedNode.authToken,
                        sha256 = hash,
                        deviceId = pairedNode.deviceId,
                        folder = folder,
                        filename = filename,
                        takenEpochSec = dateTakenEpoch,
                        totalSize = freshEntity.size,
                        resumeOffset = fileOffset,
                        contentUri = mediaItem.contentUri,
                        mimeType = mediaItem.mimeType,
                        expectedFingerprint = pairedNode.tlsFingerprint.ifEmpty { null },
                        onBytesSent = { bytesSent ->
                            if (isCancelled()) throw java.io.InterruptedIOException("Backup interrupted")
                            sessionBytesTransferred += bytesSent
                            fileOffset += bytesSent
                            bytesSinceLastWrite += bytesSent

                            val now = System.currentTimeMillis()
                            // Throttle Room writes to >=1s or >=4MB, no Room summary queries
                            if (now - lastWriteMs >= 1000L || bytesSinceLastWrite >= 4 * 1024 * 1024L) {
                                ledgerDao.updatePartOffset(freshEntity.mediaId, fileOffset)
                                lastWriteMs = now
                                bytesSinceLastWrite = 0L
                                lastPersistedOffset = fileOffset

                                val elapsedSec = ((now - sessionStartTimeMs) / 1000.0).coerceAtLeast(0.5)
                                val speedBps = (sessionBytesTransferred / elapsedSec).toLong()
                                val remainingBytes = (totalLibraryBytes - (currentUploadedBytes + sessionBytesTransferred)).coerceAtLeast(0L)
                                val etaSec = if (speedBps > 1024) remainingBytes / speedBps else -1L

                                _syncState.value = _syncState.value.copy(
                                    speedBytesPerSec = speedBps,
                                    etaSeconds = etaSec,
                                    lastProgressAt = now
                                )
                            }
                        }
                    )

                    // Flush unwritten offset if loop finished or failed
                    if (bytesSinceLastWrite > 0L && fileOffset > lastPersistedOffset) {
                        ledgerDao.updatePartOffset(freshEntity.mediaId, fileOffset)
                        bytesSinceLastWrite = 0L
                        lastPersistedOffset = fileOffset
                    }

                    if (uploadResult.isFailure && isCancelled()) return@withContext SyncOutcome.Cancelled
                    if (uploadResult.isSuccess) {
                        connection.reportSuccess(pairedNode)
                        uploadSuccess = true
                        confirmedThisRun.add(hash)
                        uploadedCount++
                        val addedBytes = (freshEntity.size - freshEntity.partOffset).coerceAtLeast(0L)
                        currentUploadedBytes += addedBytes
                        SyncNodePreferences.incrementUsedBytes(context, addedBytes)
                        val currentQuota = _quotaState.value
                        val newUsed = currentQuota.usedBytes + addedBytes
                        val newFree = (currentQuota.freeBytes - addedBytes).coerceAtLeast(0L)
                        _quotaState.value = currentQuota.copy(
                            usedBytes = newUsed,
                            freeBytes = newFree,
                            status = QuotaStateManager.computeStatus(newUsed, currentQuota.quotaBytes)
                        )
                        recordCompletion(historyDestination, freshEntity.mediaId, "UPLOADED")
                        refreshSummary()
                    } else {
                        val ex = checkNotNull(uploadResult.exceptionOrNull())
                        _syncState.value = _syncState.value.copy(speedBytesPerSec = 0L, etaSeconds = -1L, lastProgressAt = 0L)
                        if ((ex as? HttpException)?.reason == "upload_in_progress") {
                            connection.reportSuccess(pairedNode)
                            delay(1500L * (currentAttempt + 1))
                            if (isCancelled()) return@withContext SyncOutcome.Cancelled
                            val confirmation = httpClient.checkUpload(
                                activeEndpoint(), pairedNode.authToken, listOf(hash),
                                pairedNode.tlsFingerprint.ifBlank { null }
                            ).getOrNull()
                            if (confirmation?.existing?.contains(hash) == true) {
                                confirmedThisRun.add(hash)
                                recordCompletion(historyDestination, freshEntity.mediaId, "ALREADY_ON_VAULT")
                                skippedCount++
                                refreshSummary()
                                break
                            }
                            confirmation?.let {
                                fileOffset = it.partial[hash] ?: 0L
                                ledgerDao.updatePartOffset(freshEntity.mediaId, fileOffset)
                                lastPersistedOffset = fileOffset
                            }
                            currentAttempt++
                            if (currentAttempt >= 3) {
                                ledgerDao.updateStatus(freshEntity.mediaId, "PENDING", SyncError.UploadInProgress.message)
                                deferredUpload = true
                                break
                            }
                            continue
                        }
                        if (ex is OffsetMismatchException) {
                            offsetMismatchRetries++
                            if (offsetMismatchRetries > 3) {
                                val errorMsg = "Could not resume this transfer. Try the file again."
                                Log.e("SyncRepository", "Capping OffsetMismatchException retries at 3 for mediaId=${freshEntity.mediaId}: $errorMsg")
                                recordFailure(historyDestination, freshEntity.mediaId, errorMsg, currentAttempt + 1)
                                _syncState.value = _syncState.value.copy(lastError = errorMsg)
                                break
                            }
                            fileOffset = ex.serverOffset
                            ledgerDao.updatePartOffset(freshEntity.mediaId, fileOffset)
                            lastPersistedOffset = fileOffset
                            continue
                        }

                        val syncErr = SyncError.fromThrowable(ex)
                        currentAttempt++
                        if (syncErr is SyncError.StorageUnavailable) {
                            ledgerDao.updateStatus(freshEntity.mediaId, "PENDING", syncErr.message)
                            return@withContext SyncOutcome.Interrupted(syncErr)
                        }

                        if (!syncErr.canRetry || currentAttempt >= 5) {
                            if (syncErr is SyncError.QuotaExceeded || syncErr is SyncError.DiskFull) {
                                ledgerDao.markPausedQuota(freshEntity.mediaId, syncErr.message)
                                ledgerDao.pauseAllActiveForQuota(syncErr.message)
                                _syncState.value = _syncState.value.copy(lastError = syncErr.message)
                                _quotaState.value = QuotaStateManager.markError(_quotaState.value, HttpException(507, syncErr.message))
                                StorageAlertNotificationHelper.notifyIfNeeded(context, _quotaState.value)
                                return@withContext SyncOutcome.Interrupted(syncErr)
                            } else if (syncErr is SyncError.Auth) {
                                val statusCode = if (syncErr.message.contains("disabled", ignoreCase = true)) 403 else 401
                                _quotaState.value = QuotaStateManager.markError(_quotaState.value, HttpException(statusCode, syncErr.message))
                                recordFailure(historyDestination, freshEntity.mediaId, syncErr.message, currentAttempt)
                                _syncState.value = _syncState.value.copy(lastError = syncErr.message)
                                return@withContext SyncOutcome.Interrupted(syncErr)
                            }
                            recordFailure(historyDestination, freshEntity.mediaId, syncErr.message, currentAttempt)
                            _syncState.value = _syncState.value.copy(lastError = syncErr.message)
                            break
                        } else {
                            delay((1L shl currentAttempt) * 500L)
                        }
                    }
                }
            }

            SyncNodePreferences.setLastSyncTimestamp(context, System.currentTimeMillis())
            val serverUrl = SyncNodePreferences.getServerUrl(context)
            val authToken = SyncNodePreferences.getAuthToken(context)
            val fp = SyncNodePreferences.getTlsFingerprint(context)
            if (!serverUrl.isNullOrEmpty() && !authToken.isNullOrEmpty()) {
                val meResult = httpClient.getMe(serverUrl, authToken, fp)
                meResult.onSuccess { me ->
                    SyncNodePreferences.saveUserProfile(
                        context,
                        role = me.role,
                        displayName = me.displayName,
                        quotaBytes = me.quotaBytes,
                        usedBytes = me.usedBytes,
                        deviceName = me.deviceName,
                        deviceRole = me.deviceRole
                    )
                }
            }
            val exp = if (skippedCellularCount > 0) {
                when {
                    skippedCellularVideos > 0 && skippedCellularPhotos > 0 ->
                        "$skippedCellularPhotos photo(s) and $skippedCellularVideos video(s) paused (waiting for Wi-Fi)"
                    skippedCellularVideos > 0 ->
                        "$skippedCellularVideos video(s) paused (waiting for Wi-Fi)"
                    else ->
                        "$skippedCellularPhotos photo(s) paused (waiting for Wi-Fi)"
                }
            } else null

            _syncState.value = _syncState.value.copy(
                skippedCellularCount = skippedCellularCount,
                skippedCellularExplanation = exp
            )
            if (deferredUpload) SyncOutcome.Interrupted(SyncError.UploadInProgress)
            else SyncOutcome.Success(uploadedCount, skippedCount, skippedCellularCount)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            val syncErr = SyncError.fromThrowable(e)
            _syncState.value = _syncState.value.copy(lastError = syncErr.message)
            SyncOutcome.Interrupted(syncErr)
        } finally {
            try {
                ledgerDao.recoverInterruptedItems()
            } finally {
                _syncState.value = _syncState.value.copy(
                    isSyncing = false,
                    currentFileName = null,
                    speedBytesPerSec = 0L,
                    etaSeconds = -1L,
                    lastProgressAt = 0L
                )
                syncMutex.unlock()
            }
        }
    }

    private fun filterMonitoredItems(items: List<LocalMediaItem>): List<LocalMediaItem> {
        val includeVideos = BackupPreferences.isIncludeVideos(context)
        val typeFiltered = if (includeVideos) items else items.filter { !it.isVideo }

        val cameraEnabled = BackupPreferences.isCameraFolderEnabled(context)
        val screenshotsEnabled = BackupPreferences.isScreenshotsFolderEnabled(context)
        val whatsAppEnabled = BackupPreferences.isWhatsAppFolderEnabled(context)
        val downloadsEnabled = BackupPreferences.isDownloadsFolderEnabled(context)
        val customFolders = BackupPreferences.getCustomFolders(context).map { it.second.lowercase() }

        return typeFiltered.filter { item ->
            val bName = item.bucketName.lowercase()
            when {
                bName == "camera" || bName.contains("dcim") -> cameraEnabled
                bName.contains("screenshot") -> screenshotsEnabled
                bName.contains("whatsapp") -> whatsAppEnabled
                bName == "download" || bName == "downloads" -> downloadsEnabled
                customFolders.any { bName.contains(it) } -> true
                else -> false
            }
        }
    }

    private fun reconcileLedgerWithMedia(items: List<LocalMediaItem>) {
        ledgerDao.deleteOrphans(items.map { it.id })
        for (item in items) {
            val existing = ledgerDao.getByMediaId(item.id)
            if (existing == null || existing.generation != item.generationModified) {
                val entry = SyncLedgerEntity(item.id, item.generationModified, item.sizeBytes,
                    null, "PENDING", 0, null, null, 0L)
                entry.displayName = item.displayName
                entry.folderName = item.bucketName
                ledgerDao.insertOrReplace(entry)
            } else if ((item.displayName != null && existing.displayName != item.displayName) ||
                existing.folderName != item.bucketName) {
                ledgerDao.setMediaLabel(item.id, item.displayName ?: existing.displayName, item.bucketName)
            }
        }
    }

    fun retryAllFailed() {
        scope.launch {
            ledgerDao.resetAllFailed()
            ledgerDao.resumeAllPausedQuota()
            resetFullBackoff()
            refreshSummary()
            refreshQuotaState()
        }
    }

    suspend fun refreshQuotaState(force: Boolean = false): QuotaState = withContext(Dispatchers.IO) {
        val serverUrl = SyncNodePreferences.getServerUrl(context)
        val authToken = SyncNodePreferences.getAuthToken(context)
        val fp = SyncNodePreferences.getTlsFingerprint(context)
        if (serverUrl.isNullOrEmpty() || authToken.isNullOrEmpty()) {
            return@withContext _quotaState.value
        }

        if (!force && _quotaState.value.isFullOrExceeded && !canCheckServerWhileFull()) {
            return@withContext _quotaState.value
        }

        val previous = _quotaState.value
        val result = httpClient.getStatus(serverUrl, authToken, fp)
        val newState = result.fold(
            onSuccess = { statusRes ->
                val updated = QuotaStateManager.updateFromStatus(statusRes)
                SyncNodePreferences.saveUserProfile(
                    context,
                    role = SyncNodePreferences.getUserRole(context),
                    displayName = SyncNodePreferences.getDisplayName(context),
                    quotaBytes = statusRes.userQuota,
                    usedBytes = statusRes.userUsed,
                    deviceName = SyncNodePreferences.getDeviceName(context)
                )
                resetFullBackoff()
                updated
            },
            onFailure = { err ->
                QuotaStateManager.markError(previous, err)
            }
        )

        _quotaState.value = newState
        StorageAlertNotificationHelper.notifyIfNeeded(context, newState)

        // Auto-resume check: if storage is no longer full/blocked and paused items exist
        if (!newState.isStale && !newState.isBlocked && ledgerDao.getPausedQuotaCount() > 0) {
            val resumed = ledgerDao.resumeAllPausedQuota()
            if (resumed > 0) {
                refreshSummary()
                MediaSyncWorker.enqueueImmediateSync(context, force = true)
            }
        }

        newState
    }

    fun retryFailed(mediaId: Long) {
        scope.launch {
            ledgerDao.resetForRetry(mediaId)
            refreshSummary()
        }
    }

    suspend fun getQueuePreview(limit: Int): Pair<List<SyncLedgerEntity>, Int> = withContext(Dispatchers.IO) {
        if (!ledgerMatchesPairing()) return@withContext emptyList<SyncLedgerEntity>() to 0
        db.runInTransaction(java.util.concurrent.Callable {
            ledgerDao.getQueueItems(limit) to ledgerDao.queueCount
        })
    }

    private fun recordCompletion(destination: String, mediaId: Long, outcome: String) {
        val now = System.currentTimeMillis()
        db.runInTransaction {
            historyDao.record(destination, mediaId, outcome, now, null)
            ledgerDao.markDone(mediaId, now)
        }
    }

    private fun recordFailure(destination: String, mediaId: Long, message: String, attempts: Int) {
        db.runInTransaction {
            historyDao.record(destination, mediaId, "FAILED", System.currentTimeMillis(), message)
            ledgerDao.markFailed(mediaId, message, attempts)
        }
    }

    suspend fun getRecentActivity(limit: Int): List<BackupHistoryEntity> = withContext(Dispatchers.IO) {
        val node = SyncNodePreferences.getPairedNode(context) ?: return@withContext emptyList()
        val destination = SyncNodePreferences.backupDestinationKey(node).substringBeforeLast('|')
        db.runInTransaction(java.util.concurrent.Callable {
            val previous = ledgerPreferences.getString("destination", null)
            if (previous?.substringBeforeLast('|') == destination &&
                previous != ledgerPreferences.getString("history_imported", null)) {
                historyDao.importCompletedLedger(destination)
            }
            historyDao.getRecent(destination, limit)
        })
    }

    suspend fun fetchServerStatus(): Result<com.example.piphotos.net.ServerStatus> = withContext(Dispatchers.IO) {
        val isConfigured = SyncNodePreferences.isConfigured(context)
        if (!isConfigured) {
            return@withContext Result.failure(IllegalStateException("No node paired"))
        }
        val serverUrl = SyncNodePreferences.getServerUrl(context)
            ?: return@withContext Result.failure(IllegalStateException("No server URL"))
        val authToken = SyncNodePreferences.getAuthToken(context)
            ?: return@withContext Result.failure(IllegalStateException("No auth token"))
        val fingerprint = SyncNodePreferences.getTlsFingerprint(context)

        val statusRes = httpClient.getStatus(serverUrl, authToken, fingerprint)
        if (statusRes.isSuccess && SyncNodePreferences.getAuthToken(context) == authToken) {
            SyncNodePreferences.getPairedNode(context)?.let(connection::reportSuccess)
            fetchUserProfile()
        }
        statusRes
    }

    suspend fun fetchUserProfile(): Result<com.example.piphotos.net.MeResponse> = withContext(Dispatchers.IO) {
        val isConfigured = SyncNodePreferences.isConfigured(context)
        if (!isConfigured) {
            return@withContext Result.failure(IllegalStateException("No node paired"))
        }
        val serverUrl = SyncNodePreferences.getServerUrl(context)
            ?: return@withContext Result.failure(IllegalStateException("No server URL"))
        val authToken = SyncNodePreferences.getAuthToken(context)
            ?: return@withContext Result.failure(IllegalStateException("No auth token"))
        val fingerprint = SyncNodePreferences.getTlsFingerprint(context)

        val res = httpClient.getMe(serverUrl, authToken, fingerprint)
        res.onSuccess { me ->
            if (SyncNodePreferences.getAuthToken(context) != authToken) return@onSuccess
            SyncNodePreferences.saveUserProfile(
                context = context,
                role = me.role,
                displayName = me.displayName,
                quotaBytes = me.quotaBytes,
                usedBytes = me.usedBytes,
                deviceName = me.deviceName,
                deviceRole = me.deviceRole
            )
        }
        res
    }

    companion object {
        @Volatile
        private var INSTANCE: SyncRepository? = null

        fun getInstance(context: Context): SyncRepository {
            return INSTANCE ?: synchronized(this) {
                INSTANCE ?: SyncRepository(context.applicationContext).also { INSTANCE = it }
            }
        }

        fun deriveExtensionFromMimeType(mimeType: String?, isVideo: Boolean): String {
            val normalized = (mimeType ?: "").lowercase().trim()
            return when {
                normalized == "image/jpeg" || normalized == "image/jpg" -> "jpg"
                normalized == "image/png" -> "png"
                normalized == "image/heic" || normalized == "image/heif" -> "heic"
                normalized == "image/webp" -> "webp"
                normalized == "image/gif" -> "gif"
                normalized == "image/x-adobe-dng" || normalized == "image/dng" -> "dng"
                normalized == "image/tiff" -> "tiff"
                normalized == "image/bmp" || normalized == "image/x-ms-bmp" -> "bmp"
                normalized == "image/avif" -> "avif"

                normalized == "video/mp4" -> "mp4"
                normalized == "video/quicktime" -> "mov"
                normalized == "video/webm" -> "webm"
                normalized == "video/x-matroska" -> "mkv"
                normalized == "video/3gpp" || normalized == "video/3gp" -> "3gp"
                normalized == "video/x-msvideo" || normalized == "video/avi" -> "avi"

                normalized.startsWith("video/") -> "mp4"
                isVideo -> "mp4"
                else -> "jpg"
            }
        }

        fun sanitizeFilename(rawName: String?, mimeType: String?, isVideo: Boolean, mediaId: Long): String {
            val ext = deriveExtensionFromMimeType(mimeType, isVideo)
            if (rawName.isNullOrBlank()) {
                return "media_$mediaId.$ext"
            }

            var cleaned = rawName
                .replace("..", "__")
                .replace(Regex("[/\\\\:*?\"<>|\\x00-\\x1F]"), "_")
                .trim('.', ' ', '\t', '\r', '\n')

            if (cleaned.isBlank()) {
                return "media_$mediaId.$ext"
            }

            val lastDot = cleaned.lastIndexOf('.')
            val baseName = if (lastDot > 0) cleaned.substring(0, lastDot).trim() else cleaned
            val finalBase = if (baseName.isNotBlank()) baseName else "media_$mediaId"
            return "$finalBase.$ext"
        }

        fun shouldSkipForCellular(
            isVideo: Boolean,
            isCellular: Boolean,
            allowPhotosOnCellular: Boolean,
            allowVideosOnCellular: Boolean
        ): Boolean {
            if (!isCellular) return false
            return if (isVideo) !allowVideosOnCellular else !allowPhotosOnCellular
        }
    }

    fun isCellularNetwork(context: Context): Boolean {
        return try {
            val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return false
            val active = cm.activeNetwork ?: return false
            val caps = cm.getNetworkCapabilities(active) ?: return false
            caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) || !caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED)
        } catch (e: Exception) {
            false
        }
    }

    fun shouldSkipItemForCellular(isVideo: Boolean, isCellular: Boolean): Boolean {
        return shouldSkipForCellular(
            isVideo = isVideo,
            isCellular = isCellular,
            allowPhotosOnCellular = BackupPreferences.isCellularPhotosAllowed(context),
            allowVideosOnCellular = BackupPreferences.isCellularVideosAllowed(context)
        )
    }
}
