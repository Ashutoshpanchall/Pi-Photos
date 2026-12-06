package com.example.piphotos.sync

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import com.example.piphotos.net.HttpException
import com.example.piphotos.net.PiHttpClient
import com.example.piphotos.net.ServerStatus
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext

class ConnectionStateMonitor(
    private val context: Context,
    private val httpClient: PiHttpClient = PiHttpClient.getInstance(context)
) {
    private val _connectionState = MutableStateFlow<ConnectionState>(ConnectionState.NotConfigured)
    val connectionState: StateFlow<ConnectionState> = _connectionState.asStateFlow()

    private val probeLock = Mutex()
    private var pollJob: Job? = null
    private var networkCallback: ConnectivityManager.NetworkCallback? = null

    fun start(scope: CoroutineScope) {
        stop()

        // 1. ConnectivityManager callback
        val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
        val request = NetworkRequest.Builder()
            .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
            .build()

        networkCallback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                scope.launch { checkNow() }
            }

            override fun onLost(network: Network) {
                scope.launch { checkNow() }
            }
        }
        try {
            networkCallback?.let { cm?.registerNetworkCallback(request, it) }
        } catch (e: Exception) {
            // Ignore callback registration failure
        }

        // 2. Initial check + 30-second polling while screen is active
        pollJob = scope.launch {
            while (isActive) {
                checkNow()
                delay(30_000L)
            }
        }
    }

    fun stop() {
        pollJob?.cancel()
        pollJob = null
        networkCallback?.let { cb ->
            val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
            try {
                cm?.unregisterNetworkCallback(cb)
            } catch (e: Exception) {
                // Ignore
            }
        }
        networkCallback = null
    }

    private fun currentPairingMatches(node: PairedNode): Boolean =
        SyncNodePreferences.getPairedNode(context)?.authToken == node.authToken

    fun reportSuccess(node: PairedNode) {
        if (!currentPairingMatches(node)) return
        SyncNodePreferences.updateLastSeen(context)
        _connectionState.value = ConnectionState.Connected
    }

    suspend fun checkNow(): ServerStatus? = withContext(Dispatchers.IO) {
        probeLock.withLock {
            val node = SyncNodePreferences.getPairedNode(context)
            if (node == null) {
                _connectionState.value = ConnectionState.NotConfigured
                return@withLock null
            }
            val startedAt = System.currentTimeMillis()
            val fingerprint = node.tlsFingerprint.ifBlank { null }
            var url = node.endpointUrl
            var result = httpClient.getStatus(url, node.authToken, fingerprint)
            if (result.isFailure && result.exceptionOrNull() !is HttpException && fingerprint != null) {
                val candidates = SyncNodePreferences.getCandidateAddresses(context).filterNot { it == url }
                val resolved = httpClient.resolveActiveCandidate(candidates, fingerprint, serverId = node.serverId)
                if (resolved != null && currentPairingMatches(node)) {
                    url = resolved.first
                    SyncNodePreferences.setActiveAddress(context, url)
                    result = httpClient.getStatus(url, node.authToken, fingerprint)
                }
            }
            if (!currentPairingMatches(node)) return@withLock null
            if (result.isSuccess) {
                reportSuccess(node)
                return@withLock result.getOrThrow()
            }

            val error = result.exceptionOrNull()
            val reachable = error is HttpException || httpClient.getInfo(url, fingerprint).isSuccess
            if (!currentPairingMatches(node)) return@withLock null
            val lastSeen = SyncNodePreferences.getLastSeenTimestamp(context)
            if (lastSeen > startedAt) return@withLock null
            _connectionState.value = fromFailedProbe(error, reachable, lastSeen, System.currentTimeMillis())
            null
        }
    }

    companion object {
        @Volatile private var instance: ConnectionStateMonitor? = null

        fun getInstance(context: Context): ConnectionStateMonitor = instance ?: synchronized(this) {
            instance ?: ConnectionStateMonitor(context.applicationContext).also { instance = it }
        }

        internal fun fromFailedProbe(error: Throwable?, endpointReachable: Boolean, lastSeen: Long, now: Long): ConnectionState {
            val failure = error as? HttpException
            return when {
                failure?.code == 401 -> ConnectionState.ReachableAuthNeeded
                failure?.code == 403 -> ConnectionState.AccessDenied
                failure?.reason in setOf("storage_offline", "storage_unavailable") -> ConnectionState.StorageUnavailable
                endpointReachable || (lastSeen > 0L && now - lastSeen < 60_000L) -> ConnectionState.Checking
                else -> ConnectionState.Unreachable(lastSeen)
            }
        }

        fun evaluateState(
            isPaired: Boolean,
            endpointReachable: Boolean,
            authValid: Boolean,
            lastSeenMs: Long
        ): ConnectionState {
            if (!isPaired) return ConnectionState.NotConfigured
            if (endpointReachable && authValid) return ConnectionState.Connected
            if (endpointReachable && !authValid) return ConnectionState.ReachableAuthNeeded
            return ConnectionState.Unreachable(lastSeenMs)
        }
    }
}
