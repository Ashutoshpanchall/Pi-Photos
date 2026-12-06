package com.example.piphotos.db;

import androidx.room.Dao;
import androidx.room.Query;
import java.util.List;

@Dao
public interface BackupHistoryDao {
    @Query("INSERT OR REPLACE INTO backup_history "
        + "(destination, media_id, generation, outcome, event_at, size, display_name, folder_name, message) "
        + "SELECT :destination, media_id, generation, :outcome, :eventAt, size, display_name, folder_name, :message "
        + "FROM sync_ledger WHERE media_id = :mediaId")
    void record(String destination, long mediaId, String outcome, long eventAt, String message);

    @Query("INSERT OR IGNORE INTO backup_history "
        + "(destination, media_id, generation, outcome, event_at, size, display_name, folder_name, message) "
        + "SELECT :destination, s.media_id, s.generation, 'CONFIRMED', s.uploaded_at, s.size, s.display_name, s.folder_name, NULL "
        + "FROM sync_ledger s WHERE s.status = 'DONE' AND s.uploaded_at IS NOT NULL "
        + "AND NOT EXISTS (SELECT 1 FROM backup_history h WHERE h.destination = :destination "
        + "AND h.media_id = s.media_id AND h.generation = s.generation AND h.outcome != 'FAILED')")
    void importCompletedLedger(String destination);

    @Query("SELECT * FROM backup_history WHERE destination = :destination "
        + "ORDER BY event_at DESC, media_id DESC, generation DESC, outcome ASC LIMIT :limit")
    List<BackupHistoryEntity> getRecent(String destination, int limit);
}
