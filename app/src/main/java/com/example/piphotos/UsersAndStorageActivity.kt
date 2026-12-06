package com.example.piphotos

import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.os.CountDownTimer
import android.view.LayoutInflater
import android.view.View
import android.widget.TextView
import android.widget.Toast
import androidx.activity.enableEdgeToEdge
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import com.example.piphotos.databinding.ActivityUsersAndStorageBinding
import com.example.piphotos.databinding.ItemAdminUserCardBinding
import com.example.piphotos.net.AdminOverview
import com.example.piphotos.net.AdminUser
import com.example.piphotos.net.PiHttpClient
import com.example.piphotos.sync.SyncNodePreferences
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.util.Locale

class UsersAndStorageActivity : AppCompatActivity() {

    private lateinit var binding: ActivityUsersAndStorageBinding
    private val httpClient by lazy { PiHttpClient.getInstance(this) }
    private var openPairingTimer: CountDownTimer? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        ThemeManager.applyTheme(this)
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        binding = ActivityUsersAndStorageBinding.inflate(layoutInflater)
        setContentView(binding.root)

        WindowInsetsHelper.applyEdgeToEdge(
            activity = this,
            rootView = binding.usersAndStorageRoot,
            statusBarSpacer = binding.statusBarSpacer,
            topBar = binding.topBar,
            extraTopDp = 0
        )

        if (!SyncNodePreferences.isOwner(this)) {
            Toast.makeText(this, "Admin access required", Toast.LENGTH_SHORT).show()
            finish()
            return
        }

        setManagementActions(false)
        binding.btnBack.setOnClickListener {
            finish()
        }

        binding.btnRefresh.setOnClickListener {
            loadOverviewAndUsers()
        }

        binding.btnAddUser.setOnClickListener {
            AddUserBottomSheet {
                loadOverviewAndUsers()
            }.show(supportFragmentManager, AddUserBottomSheet.TAG)
        }

        binding.btnPairAnotherDevice.setOnClickListener {
            openPairingWindow()
        }

    }

    override fun onResume() {
        super.onResume()
        if (SyncNodePreferences.isOwner(this)) {
            loadOverviewAndUsers()
        }
    }

    private var refreshJob: kotlinx.coroutines.Job? = null

    private fun setManagementActions(enabled: Boolean) {
        binding.btnAddUser.isEnabled = enabled
        binding.btnPairAnotherDevice.isEnabled = enabled
    }

    private fun showManagementRequired() {
        setManagementActions(false)
        binding.tvUsersHeader.text = "VAULT USERS"
        binding.containerUsers.removeAllViews()
        binding.tvEmptyUsers.text = "This phone can back up files. Use a management device to view users or send invites."
        binding.tvEmptyUsers.visibility = View.VISIBLE
    }

    private fun loadOverviewAndUsers() {
        val serverUrl = SyncNodePreferences.getServerUrl(this) ?: ""
        val authToken = SyncNodePreferences.getAuthToken(this) ?: ""
        val fp = SyncNodePreferences.getTlsFingerprint(this)

        if (serverUrl.isEmpty() || authToken.isEmpty()) {
            Toast.makeText(this, "Storage node not connected", Toast.LENGTH_SHORT).show()
            finish()
            return
        }

        refreshJob?.cancel()
        setManagementActions(false)
        refreshJob = lifecycleScope.launch {
            val repo = com.example.piphotos.sync.SyncRepository.getInstance(this@UsersAndStorageActivity)
            val profile = repo.fetchUserProfile().getOrNull()
            if (!isActive) return@launch
            if (profile?.deviceRole == "backup" || (profile == null && SyncNodePreferences.getDeviceRole(this@UsersAndStorageActivity) == "backup")) {
                val status = com.example.piphotos.sync.ConnectionStateMonitor
                    .getInstance(this@UsersAndStorageActivity).checkNow()
                if (!isActive) return@launch
                if (status != null) {
                    bindOverview(AdminOverview(status.diskTotal, status.diskFree, status.diskReserved,
                        0L, false, emptyList(), status.allocationBytes.takeIf { it > 0 }, status.allocationUsedBytes))
                    binding.tvOverviewQuotasSum.text = ""
                } else {
                    showStorageUnavailable()
                }
                showManagementRequired()
                return@launch
            }

            // 1. Fetch overview
            val overviewResult = httpClient.getAdminOverview(serverUrl, authToken, fp)
            if (!isActive) return@launch
            overviewResult.onSuccess { overview ->
                bindOverview(overview)
            }.onFailure {
                showStorageUnavailable()
            }

            // 2. Fetch users list
            val usersResult = httpClient.listAdminUsers(serverUrl, authToken, fp)
            if (!isActive) return@launch
            usersResult.onSuccess { users ->
                setManagementActions(true)
                bindUsers(users)
            }.onFailure { error ->
                if (error is com.example.piphotos.net.HttpException && error.reason == "insufficient_device_role") {
                    showManagementRequired()
                    return@onFailure
                }
                binding.containerUsers.removeAllViews()
                binding.tvUsersHeader.text = "VAULT USERS"
                binding.tvEmptyUsers.text = when ((error as? com.example.piphotos.net.HttpException)?.code) {
                    401 -> "Pair this phone again to view vault users."
                    403 -> "This phone does not have permission to manage this vault."
                    else -> "Could not load users. Tap refresh to try again."
                }
                binding.tvEmptyUsers.visibility = View.VISIBLE
            }
        }
    }

    private fun showStorageUnavailable() {
        binding.tvOverviewFree.text = "Storage unavailable"
        binding.tvOverviewTotal.text = ""
        binding.tvOverviewQuotasSum.text = "Tap refresh to try again"
        binding.tvOverviewReserved.text = ""
        binding.tvVaultAllocation.visibility = View.GONE
        binding.pbOverviewStorage.visibility = View.INVISIBLE
        binding.layoutOverAllocatedBanner.visibility = View.GONE
    }

    private fun bindOverview(overview: AdminOverview) {
        val freeGb = overview.diskFree / (1024.0 * 1024.0 * 1024.0)
        val totalGb = overview.diskTotal / (1024.0 * 1024.0 * 1024.0)
        val reservedGb = overview.diskReserved / (1024.0 * 1024.0 * 1024.0)
        val allocatedGb = overview.allocatedQuotaTotal / (1024.0 * 1024.0 * 1024.0)

        binding.tvOverviewFree.text = String.format(Locale.US, "%.1f GiB free", freeGb)
        binding.tvOverviewTotal.text = String.format(Locale.US, "of %.1f GiB", totalGb)
        binding.tvOverviewQuotasSum.text = String.format(Locale.US, "Member limits %.1f GiB", allocatedGb)
        binding.tvOverviewReserved.text = String.format(Locale.US, "System reserve %.1f GiB", reservedGb)
        val vaultLimit = overview.vaultAllocationBytes
        val vaultUsed = overview.vaultUsedBytes
        binding.tvVaultAllocation.visibility = if (vaultLimit != null && vaultUsed != null) View.VISIBLE else View.GONE
        if (vaultLimit != null && vaultUsed != null) {
            val gib = 1024.0 * 1024.0 * 1024.0
            binding.tvVaultAllocation.text = String.format(Locale.US, "PiPhotos uses %.1f of %.1f GiB", vaultUsed / gib, vaultLimit / gib)
        }

        val usedDisk = overview.diskTotal - overview.diskFree
        val pct = if (overview.diskTotal > 0) ((usedDisk.toDouble() / overview.diskTotal.toDouble()) * 100).toInt() else 0
        binding.pbOverviewStorage.visibility = View.VISIBLE
        binding.pbOverviewStorage.progress = pct

        if (overview.overAllocated) {
            val excessBytes = overview.allocatedQuotaTotal - (overview.vaultAllocationBytes ?: overview.diskTotal)
            val excessGb = maxOf(0.0, excessBytes / (1024.0 * 1024.0 * 1024.0))
            binding.tvOverAllocatedText.text = String.format(
                Locale.US,
                "Member limits exceed the vault budget by %.1f GiB.",
                excessGb
            )
            binding.layoutOverAllocatedBanner.visibility = View.VISIBLE
        } else {
            binding.layoutOverAllocatedBanner.visibility = View.GONE
        }
    }

    private fun bindUsers(users: List<AdminUser>) {
        val container = binding.containerUsers
        container.removeAllViews()

        binding.tvUsersHeader.text = "VAULT USERS (${users.size})"
        if (users.isEmpty()) {
            binding.tvEmptyUsers.text = "No vault users yet"
            binding.tvEmptyUsers.visibility = View.VISIBLE
            return
        }
        binding.tvEmptyUsers.visibility = View.GONE

        val inflater = LayoutInflater.from(this)

        for (user in users) {
            val itemBinding = ItemAdminUserCardBinding.inflate(inflater, container, false)
            itemBinding.tvUserName.text = user.displayName

            // Role badge
            val isOwner = user.role.equals("owner", ignoreCase = true)
            itemBinding.badgeRole.text = if (isOwner) "Owner" else "Member"
            itemBinding.badgeRole.setTextColor(
                ContextCompat.getColor(this, if (isOwner) R.color.primary_blue else R.color.text_secondary)
            )

            // Status badge
            val isActive = user.status.equals("active", ignoreCase = true)
            itemBinding.badgeStatus.text = if (isActive) "Active" else "Disabled"
            itemBinding.badgeStatus.setTextColor(
                ContextCompat.getColor(this, if (isActive) R.color.status_green else R.color.status_red)
            )

            // Storage calculation
            val usedGb = user.usedBytes / (1024.0 * 1024.0 * 1024.0)
            if (user.quotaBytes == 0L) {
                itemBinding.tvStorageUsage.text = String.format(Locale.US, "%.1f GiB used · no personal limit", usedGb)
                itemBinding.tvUsagePercent.text = ""
                itemBinding.pbUserStorage.progress = 0
            } else {
                val quotaGb = user.quotaBytes / (1024.0 * 1024.0 * 1024.0)
                val pct = ((user.usedBytes.toDouble() / user.quotaBytes.toDouble()) * 100).toInt()
                itemBinding.tvStorageUsage.text = String.format(Locale.US, "%.1f GB of %.1f GiB used", usedGb, quotaGb)
                itemBinding.tvUsagePercent.text = "$pct%"
                itemBinding.pbUserStorage.progress = pct.coerceIn(0, 100)
            }

            // Footer
            val lastSeenStr = user.lastSeenAt ?: "Never"
            itemBinding.tvUserFooter.text = "${user.devicesCount} devices · Last seen $lastSeenStr"

            itemBinding.root.setOnClickListener {
                UserDetailActivity.start(this, user.id)
            }

            container.addView(itemBinding.root)
        }
    }

    private fun openPairingWindow() {
        val serverUrl = SyncNodePreferences.getServerUrl(this) ?: return
        val authToken = SyncNodePreferences.getAuthToken(this) ?: return
        val fp = SyncNodePreferences.getTlsFingerprint(this)

        lifecycleScope.launch {
            val res = httpClient.openPairing(serverUrl, authToken, fp)
            res.onSuccess { openResult ->
                showPairingOpenDialog(openResult.code, openResult.expiresInSeconds)
            }.onFailure { err ->
                Toast.makeText(this@UsersAndStorageActivity, "Failed to open pairing: ${err.message}", Toast.LENGTH_SHORT).show()
            }
        }
    }

    private fun showPairingOpenDialog(code: String, expiresInSeconds: Int) {
        val dialogView = LayoutInflater.from(this).inflate(R.layout.bottom_sheet_add_user, null)
        val containerForm = dialogView.findViewById<View>(R.id.containerForm)
        val containerResult = dialogView.findViewById<View>(R.id.containerResult)
        containerForm.visibility = View.GONE
        containerResult.visibility = View.VISIBLE

        val tvTitle = dialogView.findViewById<TextView>(R.id.tvInviteForUser)
        val tvCode = dialogView.findViewById<TextView>(R.id.tvInviteCode)
        val tvExpiry = dialogView.findViewById<TextView>(R.id.tvExpiryCountdown)
        val btnCopy = dialogView.findViewById<View>(R.id.btnCopyInviteCode)
        val btnShare = dialogView.findViewById<View>(R.id.btnShareInvite)
        val btnDone = dialogView.findViewById<View>(R.id.btnCloseSheet)
        val ivQr = dialogView.findViewById<View>(R.id.ivInviteQr)

        ivQr.visibility = View.GONE
        tvTitle.text = "Pair Another Device (Owner)"
        tvCode.text = code

        var dialog: AlertDialog? = null

        openPairingTimer?.cancel()
        val totalMs = expiresInSeconds * 1000L
        openPairingTimer = object : CountDownTimer(totalMs, 1000L) {
            override fun onTick(millisUntilFinished: Long) {
                val mins = millisUntilFinished / 60000
                val secs = (millisUntilFinished % 60000) / 1000
                tvExpiry.text = String.format(Locale.US, "Pairing window closes in %02d:%02d", mins, secs)
            }

            override fun onFinish() {
                tvExpiry.text = "Pairing window expired"
            }
        }.start()

        btnCopy.setOnClickListener {
            val clipboard = getSystemService(Context.CLIPBOARD_SERVICE) as android.content.ClipboardManager
            clipboard.setPrimaryClip(android.content.ClipData.newPlainText("Pairing Code", code))
            Toast.makeText(this, "Pairing code copied", Toast.LENGTH_SHORT).show()
        }

        btnShare.visibility = View.GONE
        btnDone.setOnClickListener {
            openPairingTimer?.cancel()
            dialog?.dismiss()
        }

        dialog = AlertDialog.Builder(this)
            .setView(dialogView)
            .setOnDismissListener { openPairingTimer?.cancel() }
            .show()
    }

    override fun onDestroy() {
        super.onDestroy()
        openPairingTimer?.cancel()
    }

    companion object {
        fun start(context: Context) {
            context.startActivity(Intent(context, UsersAndStorageActivity::class.java))
        }
    }
}
