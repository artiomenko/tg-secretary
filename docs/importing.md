# Importing past chats

The bot only sees messages sent after it was connected: the Telegram Bot API cannot download your
older history. Telegram Desktop can export it, and the importer turns that export into history files.

## Quick version

1. In **Telegram Desktop**: Settings → Advanced → **Export Telegram data**. Tick **Personal chats**,
   untick media, keep the format **HTML**.
2. **Stop the bot**, then do a dry run:

   ```powershell
   python -m secretary.importer "C:\Users\me\Downloads\Telegram Desktop\DataExport_2026-11-05" -c config.toml --dry-run
   ```

3. Run the import:

   ```powershell
   python -m secretary.importer "C:\Users\me\Downloads\Telegram Desktop\DataExport_2026-11-05" -c config.toml
   ```

4. Start the bot again.

## What happens to the chats

- All private chats are stored.
- Chats the bot can prove belong to a known contact go straight into that contact's history.
- The rest wait in `history/_import/` and are linked when the person writes to you again, or by hand
  with `/link <key> <name>`. `/imports` lists them, `/unlink <name>` undoes the last link.
- The [KB agent](kb-agent.md) summarises only the **last 30 days** of each linked chat into its card
  and topics; older messages stay searchable in the history files.

The export HTML has no user ids, only names as saved in your address book, which is why some chats
need linking.

## Full guide

[agent/IMPORT.md](../agent/IMPORT.md) covers the export options, matching rules, re-imports and what
the KB agent does with imported chats.

> The export contains all your private conversations. Delete it once the import is done, or keep it
> somewhere safe.
