import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import db
from bot.handlers import admin, user
from bot.utils import downloader
from bot.utils.helpers import build_caption, truncate_caption
from bot.keyboards.inline import after_video_kb


class CaptionTests(unittest.TestCase):
    def test_build_caption_escapes_html(self):
        result = build_caption({'title': 'Song <b>x</b> & y', 'uploader': '<Artist>'}, '{title} {uploader} {bot_username}', 'b&c')
        self.assertIn('&lt;b&gt;', result)
        self.assertIn('&amp;', result)
        self.assertNotIn('<b>', result)
        self.assertIn('&lt;Artist&gt;', result)

    def test_build_caption_survives_bad_template(self):
        self.assertIn('&lt;x&gt;', build_caption({'title': '<x>'}, '{name}', 'bot'))
        self.assertIn('&lt;x&gt;', build_caption({'title': '<x>'}, '{', 'bot'))

    def test_truncate_caption_keeps_tags_and_entities_whole(self):
        self.assertEqual(truncate_caption('<b>one &amp; two</b>', 14), '<b>one</b>')
        self.assertEqual(truncate_caption('hello <b>world</b>', 9), 'hello')
        result = truncate_caption('<b>hello world</b>', 12)
        self.assertLessEqual(len(result), 12)
        self.assertEqual(result, '<b>hello</b>')

    def test_welcome_escapes_and_handles_bad_template(self):
        self.assertIn('&lt;Joe&gt;', user.format_welcome('{name}', '<Joe>'))
        self.assertIn('&lt;Joe&gt;', user.format_welcome('{broken', '<Joe>'))


class AuditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.patch_db = patch.object(db, 'DATABASE_PATH', self.path / 'bot.db')
        self.patch_db.start()
        await db.init_db()
        user._pending_cache.clear()

    async def asyncTearDown(self):
        self.patch_db.stop()
        self.tmp.cleanup()

    async def test_upsert_reports_new_user_only_once(self):
        self.assertTrue(await db.upsert_user(1, 'a', 'A'))
        self.assertFalse(await db.upsert_user(1, 'b', 'B'))
        self.assertEqual((await db.get_user(1))[1], 'b')

    async def test_expired_temporary_ban_is_lifted(self):
        await db.upsert_user(1, None, 'A')
        await db.ban_user(1, True, int(time.time()) - 1)
        self.assertEqual(await db.clear_expired_bans(), 1)
        row = await db.get_user(1)
        self.assertEqual(row[6], 0)
        self.assertIsNone(row[11])

    async def test_ban_state_expires(self):
        await db.upsert_user(1, None, 'A')
        await db.ban_user(1, True, int(time.time()) - 1)
        self.assertEqual(await user.ban_state(1), (False, 0))
        self.assertEqual((await db.get_user(1))[6], 0)

    async def test_permanent_ban_has_no_deadline(self):
        await db.upsert_user(1, None, 'A')
        await db.ban_user(1)
        self.assertEqual(await db.clear_expired_bans(), 0)
        self.assertEqual(await user.ban_state(1), (True, 0))

    async def test_old_cover_records_are_cleaned(self):
        await db.save_video_cover('old', 1, 'url', 'youtube')
        await db.save_video_cover('new', 1, 'url', 'youtube')
        async with db._db() as con:
            await con.execute('UPDATE video_covers SET created_at=? WHERE token=?', (int(time.time()) - 8*86400, 'old'))
            await con.commit()
        self.assertEqual(await db.cleanup_video_covers(), 1)
        self.assertIsNone(await db.get_video_cover('old'))
        self.assertIsNotNone(await db.get_video_cover('new'))

    async def test_download_media_routes_spotify_to_youtube_search(self):
        meta = {'title': 'Title', 'artist': 'Artist', 'uploader': 'Artist', 'duration': 0}
        commands = []
        async def fake_exec(*cmd, **kw):
            commands.append(cmd)
            Path(cmd[cmd.index('-o') + 1]).parent.joinpath('song.mp3').write_bytes(b'a' * 2048)
            return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b'', b'')))
        with patch.object(downloader, 'spotify_meta', AsyncMock(return_value=meta)), patch.object(downloader.asyncio, 'create_subprocess_exec', side_effect=fake_exec), patch.object(downloader, '_base_opts', return_value=[]) as opts:
            result = await downloader.download_media('https://open.spotify.com/track/abc', 'spotify', workdir=self.path)
        self.assertTrue(result['audio_path'].exists())
        self.assertIn('ytsearch1:Artist - Title', commands[0])
        self.assertNotIn('https://open.spotify.com/track/abc', commands[0])
        opts.assert_called_with('youtube')
        self.assertEqual(result['meta'], meta)

    async def test_spotify_rejects_album_without_network(self):
        with self.assertRaisesRegex(RuntimeError, 'آلبوم'):
            await downloader.spotify_meta('https://open.spotify.com/album/abc')

    async def test_meta_probe_reused(self):
        async def fake_exec(*cmd, **kw):
            Path(cmd[cmd.index('-o') + 1]).parent.joinpath('song.mp3').write_bytes(b'a' * 2048)
            return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b'', b'')))
        with patch.object(downloader, 'probe_info', AsyncMock()) as probe, patch.object(downloader.asyncio, 'create_subprocess_exec', side_effect=fake_exec), patch.object(downloader, '_base_opts', return_value=[]):
            await downloader.download_media('url', 'youtube', workdir=self.path, audio_only=True, meta_probe={'title': 'X'})
        probe.assert_not_awaited()

    async def test_admin_prompts_and_cancel(self):
        await db.set_setting('caption_template', 'a <b>{title}</b> & b')
        state = SimpleNamespace(set_state=AsyncMock(), update_data=AsyncMock(), clear=AsyncMock(), get_data=AsyncMock(return_value={'cfg_key': 'caption_template'}))
        callback = SimpleNamespace(data='adm:cfg:caption_template', message=SimpleNamespace(answer=AsyncMock()), answer=AsyncMock())
        with patch.object(admin, 'get_all_settings', db.get_all_settings):
            await admin.cb_cfg(callback, state)
        self.assertIn('{title}', callback.message.answer.await_args.args[0])
        self.assertIn('&lt;b&gt;', callback.message.answer.await_args.args[0])
        message = SimpleNamespace(text='{title} - {uploader}', answer=AsyncMock())
        with patch.object(admin, 'set_setting', db.set_setting):
            await admin.msg_cfg_value(message, state, SimpleNamespace())
        self.assertEqual(await db.get_setting('caption_template'), '{title} - {uploader}')
        with patch.object(admin, 'show_main', AsyncMock()):
            await admin.cb_main(callback, state)
        self.assertGreaterEqual(state.clear.await_count, 2)

    async def test_quality_token_owner_cannot_cancel_others(self):
        await db.save_pending('token', 1, 'url', 'youtube', '{}')
        callback = SimpleNamespace(data='q:cancel:token', from_user=SimpleNamespace(id=2), answer=AsyncMock())
        with patch.object(user, 'get_pending', db.get_pending):
            await user.cb_quality(callback, SimpleNamespace())
        self.assertTrue(callback.answer.await_args.kwargs['show_alert'])
        self.assertIsNotNone(await db.get_pending('token'))

    async def test_redownload_with_token_and_missing(self):
        await db.save_video_cover('token', 123, 'url', 'youtube')
        cb = SimpleNamespace(data='redl:token', from_user=SimpleNamespace(id=1, username='a'), message=SimpleNamespace(chat=SimpleNamespace(id=123)), answer=AsyncMock())
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace()))
        with patch.object(user, 'get_video_cover', db.get_video_cover), patch.object(user, 'ban_state', AsyncMock(return_value=(False, 0))), patch.object(user, 'need_captcha', AsyncMock(return_value=False)), patch.object(user, 'check_rate_limit', AsyncMock(return_value=(True, 0))), patch.object(user, 'do_download', AsyncMock()) as download:
            await user.cb_redownload(cb, bot)
            bot.send_message.assert_awaited_once()
            self.assertEqual(download.await_args.kwargs['user_id'], 1)
            cb.data = 'redl:missing'
            await user.cb_redownload(cb, bot)
            self.assertTrue(cb.answer.await_args.kwargs['show_alert'])
        markup = after_video_kb('youtube', 'https://example.org', 'token')
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, 'redl:token')

    async def test_pending_removed_after_download_failure(self):
        await db.save_pending('token', 1, 'url', 'youtube', '{}')
        trigger = SimpleNamespace(chat=SimpleNamespace(id=123), from_user=SimpleNamespace(id=1, username='a'))
        status = SimpleNamespace(edit_text=AsyncMock())
        with patch.object(user, 'download_media', AsyncMock(side_effect=RuntimeError('failure'))), patch.object(user, 'delete_pending', db.delete_pending), patch.object(user, 'log_download', AsyncMock()):
            await user.do_download(trigger, SimpleNamespace(), 'url', 'youtube', quality_token='token', status_msg=status)
        self.assertIsNone(await db.get_pending('token'))

    async def test_pending_removed_on_audio_success(self):
        await db.save_pending('token', 1, 'url', 'youtube', '{}')
        user._pending_cache['token'] = {'user_id': 1}
        audio = self.path / 'audio.mp3'
        audio.write_bytes(b'data')
        result = {'meta': {'title': 'x'}, 'audio_path': audio, 'video_path': None}
        bot = SimpleNamespace(send_audio=AsyncMock(return_value=SimpleNamespace(message_id=5)))
        trigger = SimpleNamespace(chat=SimpleNamespace(id=1), from_user=SimpleNamespace(id=1, username='a'))
        status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
        with patch.object(user, 'download_media', AsyncMock(return_value=result)), patch.object(user, 'delete_pending', db.delete_pending), patch.object(user, 'log_download', AsyncMock()):
            await user.do_download(trigger, bot, 'url', 'youtube', quality_token='token', status_msg=status, audio_only=True)
        self.assertIsNone(await db.get_pending('token'))
        self.assertNotIn('token', user._pending_cache)

    async def test_throttle_prunes_old_users(self):
        from bot.middlewares.throttle import ThrottleMiddleware
        from aiogram.types import Message, Chat, User
        from datetime import datetime
        with patch('bot.middlewares.throttle.time.monotonic', return_value=100):
            throttle = ThrottleMiddleware()
        throttle._last = {1: 100, 2: 380}
        event = Message(message_id=1, date=datetime.now(), chat=Chat(id=3, type='private'), from_user=User(id=3, is_bot=False, first_name='a'))
        with patch('bot.middlewares.throttle.time.monotonic', return_value=401):
            await throttle(AsyncMock(), event, {'event_from_user': event.from_user})
        self.assertNotIn(1, throttle._last)
        self.assertIn(2, throttle._last)
        self.assertIn(3, throttle._last)

    async def test_existing_database_migrates_without_losing_rows(self):
        legacy = self.path / 'legacy.db'
        con = sqlite3.connect(legacy)
        con.executescript("""
            CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT, fullname TEXT,
                lang TEXT DEFAULT 'fa', joined_at INTEGER, last_seen INTEGER,
                is_banned INTEGER DEFAULT 0, downloads INTEGER DEFAULT 0,
                is_verified INTEGER DEFAULT 0, verified_at INTEGER, warnings INTEGER DEFAULT 0);
            CREATE TABLE video_covers (token TEXT PRIMARY KEY, chat_id INTEGER NOT NULL,
                url TEXT NOT NULL, platform TEXT NOT NULL);
            INSERT INTO users(user_id, username, is_banned) VALUES(1, 'legacy', 1);
            INSERT INTO video_covers VALUES('old', 123, 'url', 'youtube');
        """)
        con.commit()
        con.close()
        with patch.object(db, 'DATABASE_PATH', legacy):
            await db.init_db()
            row = await db.get_user(1)
            self.assertEqual(row[1], 'legacy')
            self.assertEqual(row[6], 1)
            self.assertIsNone(row[11])
            self.assertEqual(await db.get_video_cover('old'), (123, 'url', 'youtube'))
            self.assertEqual(await db.cleanup_video_covers(), 0)
            async with db._db() as con:
                async with con.execute('PRAGMA busy_timeout') as cur:
                    self.assertEqual((await cur.fetchone())[0], 5000)

    async def test_spotify_oembed_success_and_failure(self):
        response = AsyncMock()
        response.raise_for_status = lambda: None
        response.json.return_value = {'title': 'Title', 'author_name': 'Artist', 'thumbnail_url': 'https://image.test/cover'}
        class Context:
            def __init__(self, obj): self.obj = obj
            async def __aenter__(self): return self.obj
            async def __aexit__(self, *args): return False
        session = SimpleNamespace(get=lambda *args, **kwargs: Context(response))
        with patch.object(downloader.aiohttp, 'ClientSession', return_value=Context(session)):
            data = await downloader.spotify_meta('https://open.spotify.com/track/abc?si=123')
        self.assertEqual((data['id'], data['title'], data['artist']), ('abc', 'Title', 'Artist'))
        response.raise_for_status = lambda: (_ for _ in ()).throw(ValueError('unavailable'))
        with patch.object(downloader.aiohttp, 'ClientSession', return_value=Context(session)):
            with self.assertRaisesRegex(RuntimeError, 'در دسترس نیست'):
                await downloader.spotify_meta('https://open.spotify.com/track/abc')

    async def test_video_discovery_rejects_audio_only_result(self):
        async def fake_exec(*cmd, **kw):
            Path(cmd[cmd.index('-o') + 1]).parent.joinpath('only.m4a').write_bytes(b'a' * 2048)
            return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b'', b'')))
        with patch.object(downloader.asyncio, 'create_subprocess_exec', side_effect=fake_exec), patch.object(downloader, '_base_opts', return_value=[]):
            with self.assertRaisesRegex(RuntimeError, 'فقط صدا'):
                await downloader.download_media('url', 'youtube', workdir=self.path, meta_probe={'title': 'x'})

    async def test_pending_removed_if_configuration_fails(self):
        await db.save_pending('token', 1, 'url', 'youtube', '{}')
        trigger = SimpleNamespace(chat=SimpleNamespace(id=123), from_user=SimpleNamespace(id=1, username='a'))
        status = SimpleNamespace(edit_text=AsyncMock())
        with patch.object(user, 'get_setting', AsyncMock(side_effect=ValueError('bad setting'))), patch.object(user, 'delete_pending', db.delete_pending), patch.object(user, 'log_download', AsyncMock()):
            await user.do_download(trigger, SimpleNamespace(), 'url', 'youtube', quality_token='token', status_msg=status)
        self.assertIsNone(await db.get_pending('token'))

    async def test_audio_auto_delete(self):
        audio = self.path / 'song.mp3'
        audio.write_bytes(b'abc')
        result = {'meta': {'title': '<song>', 'artist': 'a&b'}, 'audio_path': audio, 'video_path': None}
        bot = SimpleNamespace(send_audio=AsyncMock(return_value=SimpleNamespace(message_id=7)))
        trigger = SimpleNamespace(chat=SimpleNamespace(id=1), from_user=SimpleNamespace(id=1, username='a'))
        status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
        async def settings(key, default=''):
            return '1' if key == 'auto_delete_hours' else default
        with patch.object(user, 'get_setting', side_effect=settings), patch.object(user, 'download_media', AsyncMock(return_value=result)), patch.object(user, 'queue_auto_delete', AsyncMock()) as queue, patch.object(user, 'log_download', AsyncMock()):
            await user.do_download(trigger, bot, 'url', 'spotify', status_msg=status)
        queue.assert_awaited_once_with(1, 7, 1.0)
        self.assertIn('&lt;song&gt;', bot.send_audio.await_args.kwargs['caption'])
        self.assertIn('a&amp;b', bot.send_audio.await_args.kwargs['caption'])


if __name__ == '__main__':
    unittest.main()
