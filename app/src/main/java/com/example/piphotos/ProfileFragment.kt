package com.example.piphotos

import android.content.Intent
import android.os.Bundle
import android.view.HapticFeedbackConstants
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.core.content.ContextCompat
import androidx.fragment.app.Fragment
import androidx.lifecycle.lifecycleScope
import com.example.piphotos.media.LiquidGlass
import kotlinx.coroutines.launch
import com.example.piphotos.databinding.FragmentProfileBinding
import com.example.piphotos.databinding.ItemNodeUserBinding
import com.example.piphotos.sync.DevicePairingBottomSheet
import com.example.piphotos.sync.SyncNodePreferences

class ProfileFragment : Fragment() {

    private var _binding: FragmentProfileBinding? = null
    private val binding get() = _binding!!

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?
    ): View {
        _binding = FragmentProfileBinding.inflate(inflater, container, false)
        return binding.root
    }

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)
        LiquidGlass.applySection(binding.headerProfile, binding.glassScrollContent)

        binding.btnProfileSetupPi.setOnClickListener {
            DevicePairingBottomSheet {
                bindDeviceStorage()
                renderUsersList()
            }.show(childFragmentManager, DevicePairingBottomSheet.TAG)
        }

        // Dynamic People on this Node list (only if connected to a node with users)
        renderUsersList()

        // Users & Storage Activity (Owner Only)
        binding.rowUsersAndStorage.setOnClickListener {
            UsersAndStorageActivity.start(requireContext())
        }

        // Storage Distribution Rebalance Sheet
        binding.btnRebalanceStorage.setOnClickListener {
            StorageDistributionBottomSheet {
                bindDeviceStorage()
                renderUsersList()
            }.show(childFragmentManager, StorageDistributionBottomSheet.TAG)
        }

        // Invite User
        binding.btnInviteUser.setOnClickListener {
            startActivity(Intent(requireContext(), InviteUserActivity::class.java))
        }

        // Node & Network Preferences
        binding.rowRemoteNode.setOnClickListener {
            startActivity(Intent(requireContext(), NetworkPreferencesActivity::class.java))
        }

        binding.rowPipeline.setOnClickListener {
            startActivity(Intent(requireContext(), NodePreferencesActivity::class.java))
        }

        binding.btnSignOut.setOnClickListener {
            AlertDialog.Builder(requireContext())
                .setTitle("Sign Out?")
                .setMessage("This will sign out of your account on this device.")
                .setPositiveButton("Sign Out") { _, _ ->
                    NodeRepository.signOut()
                    Toast.makeText(requireContext(), "Signed out. Re-authenticate to access your account.", Toast.LENGTH_LONG).show()
                }
                .setNegativeButton("Cancel", null)
                .show()
        }

        setupThemeToggle()
        bindDeviceStorage()
    }

    override fun onResume() {
        super.onResume()
        bindDeviceStorage()
        renderUsersList()
    }

    private fun bindDeviceStorage() {
        _binding?.let { b ->
            val context = context ?: return
            val isPaired = SyncNodePreferences.isPaired(context)
            if (isPaired) {
                val syncRepo = com.example.piphotos.sync.SyncRepository.getInstance(context)
                val isOwner = SyncNodePreferences.isOwner(context)
                val displayName = SyncNodePreferences.getDisplayName(context).ifEmpty { "Member" }

                viewLifecycleOwner.lifecycleScope.launch {
                    val res = syncRepo.fetchServerStatus()
                    res.onSuccess { status ->
                        val usedGb = status.userUsed / (1024.0 * 1024.0 * 1024.0)
                        val quotaGb = status.userQuota / (1024.0 * 1024.0 * 1024.0)
                        val freeGb = status.userFree / (1024.0 * 1024.0 * 1024.0)

                        if (!isOwner) {
                            if (status.userQuota == 0L) {
                                b.tvQuotaUsed.text = String.format(java.util.Locale.US, "Joined as %s · %.1f GB used", displayName, usedGb)
                                b.tvQuotaFree.text = "Unlimited"
                                b.pbPersonalQuota.progress = 0
                            } else {
                                val pct = ((status.userUsed.toDouble() / status.userQuota.toDouble()) * 100).toInt()
                                b.tvQuotaUsed.text = String.format(java.util.Locale.US, "Joined as %s · %.1f GB of %.0f GB used", displayName, usedGb, quotaGb)
                                b.tvQuotaFree.text = String.format(java.util.Locale.US, "%.1f GB free", freeGb)
                                b.pbPersonalQuota.progress = pct.coerceIn(0, 100)
                            }
                        } else {
                            if (status.userQuota == 0L) {
                                b.tvQuotaUsed.text = String.format(java.util.Locale.US, "%.1f GB used (Unlimited)", usedGb)
                                b.tvQuotaFree.text = "Unlimited"
                                b.pbPersonalQuota.progress = 0
                            } else {
                                val pct = ((status.userUsed.toDouble() / status.userQuota.toDouble()) * 100).toInt()
                                b.tvQuotaUsed.text = String.format(java.util.Locale.US, "%.1f GB of %.0f GB used", usedGb, quotaGb)
                                b.tvQuotaFree.text = String.format(java.util.Locale.US, "%.1f GB free", freeGb)
                                b.pbPersonalQuota.progress = pct.coerceIn(0, 100)
                            }
                        }
                    }
                }
            } else {
                try {
                    val stat = android.os.StatFs(android.os.Environment.getDataDirectory().path)
                    val blockSize = stat.blockSizeLong
                    val totalBlocks = stat.blockCountLong
                    val availableBlocks = stat.availableBlocksLong

                    val totalGB = (totalBlocks * blockSize) / (1024.0 * 1024.0 * 1024.0)
                    val freeGB = (availableBlocks * blockSize) / (1024.0 * 1024.0 * 1024.0)
                    val usedGB = maxOf(0.0, totalGB - freeGB)
                    val percent = if (totalGB > 0) ((usedGB / totalGB) * 100).toInt() else 0

                    b.tvQuotaUsed.text = "${String.format(java.util.Locale.US, "%.1f", usedGB)} GB of ${String.format(java.util.Locale.US, "%.0f", totalGB)} GB used"
                    b.tvQuotaFree.text = "${String.format(java.util.Locale.US, "%.1f", freeGB)} GB free"
                    b.pbPersonalQuota.progress = percent
                } catch (_: Exception) {
                    b.tvQuotaUsed.text = "Internal Storage"
                    b.tvQuotaFree.text = "Available"
                    b.pbPersonalQuota.progress = 10
                }
            }
        }
    }

    private fun renderUsersList() {
        val b = _binding ?: return
        val context = context ?: return
        val isPaired = SyncNodePreferences.isPaired(context)
        if (!isPaired) {
            b.cardPersonalQuota.visibility = View.GONE
            b.layoutPeopleSection.visibility = View.GONE
            b.layoutNodePill.visibility = View.GONE
            b.rowRemoteNode.visibility = View.GONE
            b.rowPipeline.visibility = View.GONE
            b.btnSignOut.visibility = View.GONE
            b.cardProfilePiOptIn.visibility = View.VISIBLE
            b.containerUsersList.removeAllViews()
            return
        }

        val isOwner = SyncNodePreferences.isOwner(context)

        b.cardProfilePiOptIn.visibility = View.GONE
        b.cardPersonalQuota.visibility = View.VISIBLE
        b.rowPipeline.visibility = View.VISIBLE

        b.rowUsersAndStorage.visibility = if (isOwner) View.VISIBLE else View.GONE
        b.dividerUsersAndStorage.visibility = if (isOwner) View.VISIBLE else View.GONE

        val pairedNode = SyncNodePreferences.getPairedNode(context)
        val nodeName = pairedNode?.nodeName ?: NodeRepository.nodeName
        b.layoutNodePill.visibility = if (nodeName.isNotEmpty()) View.VISIBLE else View.GONE

        val users = NodeRepository.getUsers()
        b.layoutPeopleSection.visibility = if (isOwner && users.isNotEmpty()) View.VISIBLE else View.GONE
        b.rowRemoteNode.visibility = if (NodeRepository.remoteNodeDomain.isNotEmpty()) View.VISIBLE else View.GONE
        b.btnSignOut.visibility = if (users.isNotEmpty()) View.VISIBLE else View.GONE

        val container = b.containerUsersList
        container.removeAllViews()
        if (users.isEmpty()) return

        val inflater = LayoutInflater.from(requireContext())

        for ((index, user) in users.withIndex()) {
            val userBinding = ItemNodeUserBinding.inflate(inflater, container, false)
            userBinding.tvUserInitials.text = user.initials
            userBinding.tvUserName.text = user.name
            userBinding.badgeUserRole.text = user.role
            userBinding.tvUserStorageSummary.text = "${String.format("%.1f", user.usedGB)} GB / ${String.format("%.1f", user.quotaGB)} GB (${user.role})"

            userBinding.dividerUserRow.visibility = if (index == users.size - 1) View.GONE else View.VISIBLE

            setupUserRow(userBinding.root, user.id, user.name)
            container.addView(userBinding.root)
        }
    }

    private fun setupUserRow(row: View, userId: String, userName: String) {
        row.setOnClickListener {
            UserDetailActivity.start(requireContext(), userId)
        }

        row.setOnLongClickListener {
            it.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS)
            showUserAdminQuickMenu(userId, userName)
            true
        }
    }

    private fun showUserAdminQuickMenu(userId: String, userName: String) {
        val user = NodeRepository.getUser(userId) ?: return
        val toggleAction = if (user.isActive) "Suspend Access" else "Enable Access"

        val options = arrayOf(
            "View Full Profile & Storage",
            "Modify Quota Limit (${String.format("%.0f", user.quotaGB)} GB)",
            toggleAction,
            "Remove from Node"
        )

        AlertDialog.Builder(requireContext())
            .setTitle("User Management: $userName")
            .setItems(options) { _, which ->
                when (which) {
                    0 -> UserDetailActivity.start(requireContext(), userId, openQuota = false)
                    1 -> UserDetailActivity.start(requireContext(), userId, openQuota = true)
                    2 -> {
                        if (user.role.equals("Admin", ignoreCase = true) || user.id == "u1") {
                            Toast.makeText(requireContext(), "Primary admin account cannot be suspended", Toast.LENGTH_SHORT).show()
                        } else {
                            val active = NodeRepository.toggleUserStatus(userId)
                            renderUsersList()
                            val msg = if (active) "Access restored for ${user.name}" else "Access suspended for ${user.name}"
                            Toast.makeText(requireContext(), msg, Toast.LENGTH_SHORT).show()
                        }
                    }
                    3 -> {
                        if (user.role.equals("Admin", ignoreCase = true) || user.id == "u1") {
                            Toast.makeText(requireContext(), "Primary admin account cannot be removed", Toast.LENGTH_SHORT).show()
                        } else {
                            AlertDialog.Builder(requireContext())
                                .setTitle("Remove $userName?")
                                .setMessage("Revoke access and purge ${user.usedGB} GB of media?")
                                .setPositiveButton("Remove") { _, _ ->
                                    val removed = NodeRepository.removeUser(userId)
                                    if (removed) {
                                        renderUsersList()
                                        bindDeviceStorage()
                                        Toast.makeText(requireContext(), "$userName removed from node", Toast.LENGTH_SHORT).show()
                                    } else {
                                        Toast.makeText(requireContext(), "Failed to remove user", Toast.LENGTH_SHORT).show()
                                    }
                                }
                                .setNegativeButton("Cancel", null)
                                .show()
                        }
                    }
                }
            }
            .show()
    }

    private fun setupThemeToggle() {
        val currentMode = ThemeManager.getThemeMode(requireContext())
        updateThemePills(currentMode)

        binding.btnThemeLight.setOnClickListener {
            if (ThemeManager.getThemeMode(requireContext()) != ThemeManager.THEME_LIGHT) {
                ThemeManager.setThemeMode(requireContext(), ThemeManager.THEME_LIGHT)
                updateThemePills(ThemeManager.THEME_LIGHT)
            }
        }

        binding.btnThemeDark.setOnClickListener {
            if (ThemeManager.getThemeMode(requireContext()) != ThemeManager.THEME_DARK) {
                ThemeManager.setThemeMode(requireContext(), ThemeManager.THEME_DARK)
                updateThemePills(ThemeManager.THEME_DARK)
            }
        }

        binding.btnThemeSystem.setOnClickListener {
            if (ThemeManager.getThemeMode(requireContext()) != ThemeManager.THEME_SYSTEM) {
                ThemeManager.setThemeMode(requireContext(), ThemeManager.THEME_SYSTEM)
                updateThemePills(ThemeManager.THEME_SYSTEM)
            }
        }
    }

    private fun updateThemePills(mode: String) {
        val activeBg = R.drawable.bg_pill_capsule
        val activeText = ContextCompat.getColor(requireContext(), R.color.text_primary)
        val inactiveText = ContextCompat.getColor(requireContext(), R.color.section_detail)

        binding.btnThemeLight.background = if (mode == ThemeManager.THEME_LIGHT) ContextCompat.getDrawable(requireContext(), activeBg) else null
        binding.btnThemeLight.setTextColor(if (mode == ThemeManager.THEME_LIGHT) activeText else inactiveText)

        binding.btnThemeDark.background = if (mode == ThemeManager.THEME_DARK) ContextCompat.getDrawable(requireContext(), activeBg) else null
        binding.btnThemeDark.setTextColor(if (mode == ThemeManager.THEME_DARK) activeText else inactiveText)

        binding.btnThemeSystem.background = if (mode == ThemeManager.THEME_SYSTEM) ContextCompat.getDrawable(requireContext(), activeBg) else null
        binding.btnThemeSystem.setTextColor(if (mode == ThemeManager.THEME_SYSTEM) activeText else inactiveText)
    }

    override fun onDestroyView() {
        super.onDestroyView()
        _binding = null
    }

    companion object {
        fun newInstance() = ProfileFragment()
    }
}
