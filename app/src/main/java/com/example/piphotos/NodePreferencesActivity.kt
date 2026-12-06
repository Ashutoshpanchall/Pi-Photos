package com.example.piphotos

import android.content.res.ColorStateList
import android.os.Bundle
import android.view.View
import android.widget.Toast
import androidx.activity.enableEdgeToEdge
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import com.example.piphotos.databinding.ActivityNodePreferencesBinding
import com.example.piphotos.net.PiHttpClient
import com.example.piphotos.sync.ConnectionState
import com.example.piphotos.sync.ConnectionStateMonitor
import com.example.piphotos.sync.SyncNodePreferences
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.util.Locale

class NodePreferencesActivity : AppCompatActivity() {

    private lateinit var binding: ActivityNodePreferencesBinding
    private var refreshJob: kotlinx.coroutines.Job? = null
    private val monitor by lazy { ConnectionStateMonitor.getInstance(this) }
    private val httpClient by lazy { PiHttpClient.getInstance(this) }

    override fun onCreate(savedInstanceState: Bundle?) {
        ThemeManager.applyTheme(this)
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        binding = ActivityNodePreferencesBinding.inflate(layoutInflater)
        setContentView(binding.root)

        WindowInsetsHelper.applyEdgeToEdge(
            activity = this,
            rootView = binding.nodePrefsRoot,
            statusBarSpacer = binding.statusBarSpacer,
            topBar = binding.nodePrefsTopBar,
            extraTopDp = 0
        )

        binding.btnNodeBack.setOnClickListener {
            finish()
        }

        binding.btnNodeRefresh.setOnClickListener {
            loadNodeMetrics()
        }

        binding.btnTestConnection.setOnClickListener {
            loadNodeMetrics()
        }

        binding.btnUnpairNode.setOnClickListener {
            AlertDialog.Builder(this)
                .setTitle("Unpair Storage Node?")
                .setMessage("Your local photos will remain on this device. Automated cloud backup will be disabled until you pair again.")
                .setPositiveButton("Unpair") { _, _ ->
                    SyncNodePreferences.clear(this)
                    Toast.makeText(this, "Storage node unpaired", Toast.LENGTH_SHORT).show()
                    finish()
                }
                .setNegativeButton("Cancel", null)
                .show()
        }

        loadNodeMetrics()
    }

    private fun loadNodeMetrics() {
        val isConfigured = SyncNodePreferences.isConfigured(this)
        if (!isConfigured) {
            binding.layoutUnpairedState.visibility = View.VISIBLE
            binding.layoutPairedContent.visibility = View.GONE
            return
        }

        binding.layoutUnpairedState.visibility = View.GONE
        binding.layoutPairedContent.visibility = View.VISIBLE

        val serverUrl = SyncNodePreferences.getServerUrl(this) ?: ""
        val nodeName = SyncNodePreferences.getNodeName(this) ?: "Storage Node"
        val fingerprint = SyncNodePreferences.getTlsFingerprint(this)

        binding.tvNodeName.text = nodeName
        binding.tvNodeAddress.text = serverUrl
        binding.tvCertificateFingerprint.text = fingerprint ?: "Pinned on first use"

        binding.tvNodeStatus.text = "Checking..."
        binding.dotNodeStatus.backgroundTintList = ColorStateList.valueOf(
            ContextCompat.getColor(this, R.color.status_amber)
        )

        refreshJob?.cancel()
        refreshJob = lifecycleScope.launch {
            val status = monitor.checkNow()
            if (!isActive) return@launch
            val (description, color) = when (monitor.connectionState.value) {
                ConnectionState.Connected -> "Connected" to R.color.status_green
                ConnectionState.StorageUnavailable -> "Backup drive unavailable" to R.color.status_amber
                ConnectionState.ReachableAuthNeeded -> "Pair this phone again" to R.color.status_amber
                ConnectionState.AccessDenied -> "Access denied" to R.color.status_amber
                ConnectionState.Checking -> "Connection interrupted" to R.color.status_amber
                ConnectionState.NotConfigured, is ConnectionState.Unreachable -> "Unreachable" to R.color.status_red
            }
            binding.tvNodeStatus.text = description
            binding.dotNodeStatus.backgroundTintList = ColorStateList.valueOf(
                ContextCompat.getColor(this@NodePreferencesActivity, color)
            )

            val address = SyncNodePreferences.getServerUrl(this@NodePreferencesActivity) ?: serverUrl
            binding.tvNodeAddress.text = address
            val absent = "Unavailable"
            binding.tvDiskTotal.text = status?.let { formatBytes(it.diskTotal) } ?: absent
            binding.tvDiskUsed.text = status?.let { formatBytes(it.diskUsed) } ?: absent
            binding.tvDiskFree.text = status?.let { formatBytes(it.diskFree) } ?: absent
            binding.tvDiskReserved.text = status?.let { formatBytes(it.diskReserved) } ?: absent
            binding.tvUserQuota.text = status?.let {
                if (it.userQuota == 0L) "No personal limit" else formatBytes(it.userQuota)
            } ?: absent
            binding.tvUserUsed.text = status?.let { formatBytes(it.userUsed) } ?: absent
            binding.tvUserFree.text = status?.let { formatBytes(it.availableBytes) } ?: absent
            binding.tvUserFiles.text = status?.let { "${it.userFileCount} items backed up" } ?: absent
            httpClient.getInfo(address, fingerprint).onSuccess { (info, _) ->
                if (!isActive) return@launch
                binding.tvNodeName.text = info.name
                binding.tvProtocolVersion.text = info.version
            }
        }
    }

    private fun formatBytes(bytes: Long): String {
        if (bytes <= 0) return "0 B"
        val units = arrayOf("B", "KiB", "MiB", "GiB", "TiB")
        var size = bytes.toDouble()
        var unitIndex = 0
        while (size >= 1024 && unitIndex < units.size - 1) {
            size /= 1024
            unitIndex++
        }
        return String.format(Locale.US, "%.1f %s", size, units[unitIndex])
    }
}
