package com.example.piphotos

import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import androidx.activity.enableEdgeToEdge
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.example.piphotos.databinding.ActivityBackupActivityLogBinding
import com.example.piphotos.databinding.ItemActivityLogBinding
import com.example.piphotos.db.BackupHistoryEntity
import com.example.piphotos.sync.SyncRepository
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale

class BackupActivityLogActivity : AppCompatActivity() {

    private lateinit var binding: ActivityBackupActivityLogBinding
    private val adapter = LogAdapter()
    private var loadJob: Job? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        ThemeManager.applyTheme(this)
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        binding = ActivityBackupActivityLogBinding.inflate(layoutInflater)
        setContentView(binding.root)

        WindowInsetsHelper.applyEdgeToEdge(
            activity = this,
            rootView = binding.activityLogRoot,
            statusBarSpacer = binding.statusBarSpacer,
            topBar = binding.topBarLog,
            extraTopDp = 0
        )

        binding.btnLogBack.setOnClickListener {
            finish()
        }

        binding.btnLogRefresh.setOnClickListener {
            loadActivityLogs()
        }

        binding.rvActivityLog.layoutManager = LinearLayoutManager(this)
        binding.rvActivityLog.adapter = adapter

        loadActivityLogs()
    }

    private fun loadActivityLogs() {
        loadJob?.cancel()
        loadJob = lifecycleScope.launch {
            val items = SyncRepository.getInstance(this@BackupActivityLogActivity).getRecentActivity(100)
            binding.tvLogSummaryStats.text = when (items.size) {
                0 -> "No activity recorded"
                1 -> "1 recent backup event"
                else -> "${items.size} recent backup events"
            }
            binding.tvLogEmpty.visibility = if (items.isEmpty()) View.VISIBLE else View.GONE
            binding.rvActivityLog.visibility = if (items.isEmpty()) View.GONE else View.VISIBLE
            adapter.submitList(items)
        }
    }

    private sealed interface Row {
        data class Day(val title: String) : Row
        data class Entry(val event: BackupHistoryEntity) : Row
    }

    private class LogAdapter : RecyclerView.Adapter<RecyclerView.ViewHolder>() {
        private var rows: List<Row> = emptyList()

        fun submitList(events: List<BackupHistoryEntity>) {
            val formatter = SimpleDateFormat("EEE, d MMM yyyy", Locale.getDefault())
            val now = Calendar.getInstance()
            val today = formatter.format(now.time)
            now.add(Calendar.DATE, -1)
            val yesterday = formatter.format(now.time)
            rows = buildList {
                events.groupBy { formatter.format(Date(it.eventAt)) }.forEach { (day, entries) ->
                    add(Row.Day(when (day) {
                        today -> "Today"
                        yesterday -> "Yesterday"
                        else -> day
                    }))
                    entries.forEach { add(Row.Entry(it)) }
                }
            }
            notifyDataSetChanged()
        }

        override fun getItemViewType(position: Int): Int = if (rows[position] is Row.Day) 0 else 1

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): RecyclerView.ViewHolder {
            if (viewType == 0) {
                return DayViewHolder(TextView(parent.context).apply {
                    textSize = 15f
                    setTypeface(typeface, android.graphics.Typeface.BOLD)
                    setTextColor(ContextCompat.getColor(context, R.color.text_secondary))
                    val inset = (12 * resources.displayMetrics.density).toInt()
                    setPadding(0, inset, 0, inset)
                    isAccessibilityHeading = true
                })
            }
            return LogViewHolder(ItemActivityLogBinding.inflate(LayoutInflater.from(parent.context), parent, false))
        }

        override fun onBindViewHolder(holder: RecyclerView.ViewHolder, position: Int) {
            when (val row = rows[position]) {
                is Row.Day -> (holder as DayViewHolder).label.text = row.title
                is Row.Entry -> (holder as LogViewHolder).bind(row.event)
            }
        }

        override fun getItemCount(): Int = rows.size
    }

    private class DayViewHolder(val label: TextView) : RecyclerView.ViewHolder(label)

    private class LogViewHolder(private val binding: ItemActivityLogBinding) :
        RecyclerView.ViewHolder(binding.root) {

        fun bind(item: BackupHistoryEntity) {
            val context = binding.root.context
            binding.tvLogFileName.text = item.displayName?.takeIf { it.isNotBlank() } ?: "Unnamed media"
            val time = android.text.format.DateFormat.getTimeFormat(context).format(Date(item.eventAt))
            binding.tvLogDetails.text = "${formatBytes(item.size)} · $time"
            val failed = item.outcome == "FAILED"
            val detail = if (failed) item.message else item.folderName
            binding.tvLogHashOrError.text = detail.orEmpty()
            binding.tvLogHashOrError.visibility = if (detail.isNullOrBlank()) View.GONE else View.VISIBLE
            binding.tvLogBadge.text = when (item.outcome) {
                "UPLOADED" -> "Uploaded"
                "ALREADY_ON_VAULT" -> "On vault"
                "FAILED" -> "Failed"
                else -> "Backed up"
            }
            val color = ContextCompat.getColor(context, if (failed) R.color.status_red else R.color.status_green)
            binding.tvLogBadge.setTextColor(color)
            binding.ivLogStatusIcon.setImageResource(if (failed) R.drawable.ic_alert else R.drawable.ic_check)
            binding.ivLogStatusIcon.setColorFilter(color)
        }
    }

    companion object {
        fun formatBytes(bytes: Long): String {
            if (bytes <= 0) return "0 B"
            val units = arrayOf("B", "KB", "MB", "GB", "TB")
            var size = bytes.toDouble()
            var unitIndex = 0
            while (size >= 1024 && unitIndex < units.size - 1) {
                size /= 1024
                unitIndex++
            }
            return String.format(Locale.US, "%.1f %s", size, units[unitIndex])
        }
    }
}
