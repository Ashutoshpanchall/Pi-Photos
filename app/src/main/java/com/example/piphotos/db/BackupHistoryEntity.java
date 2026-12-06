package com.example.piphotos.db;

import androidx.annotation.NonNull;
import androidx.room.ColumnInfo;
import androidx.room.Entity;
import androidx.room.Index;

@Entity(
    tableName = "backup_history",
    primaryKeys = {"destination", "media_id", "generation", "outcome"},
    indices = {@Index(value = {"destination", "event_at"})}
)
public class BackupHistoryEntity {
    @NonNull public String destination = "";
    @ColumnInfo(name = "media_id") public long mediaId;
    public long generation;
    @NonNull public String outcome = "";
    @ColumnInfo(name = "event_at") public long eventAt;
    public long size;
    @ColumnInfo(name = "display_name") public String displayName;
    @ColumnInfo(name = "folder_name") public String folderName;
    public String message;
}
