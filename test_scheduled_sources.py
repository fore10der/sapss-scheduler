import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Chat, MessageOriginChannel

from bot import _callback, _message
from storage import Store

UTC = timezone.utc
TEXT = {'kind': 'text', 'text': 'Original', 'entities': []}
ALBUM = {'kind': 'album', 'media': [
    {'file_id': 'a', 'caption': 'first', 'caption_entities': []},
    {'file_id': 'b', 'caption': 'second', 'caption_entities': []}]}


class ScheduledSourceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'queue.db')
        self.addCleanup(self.store.close)
        self.start = datetime.now(UTC) + timedelta(hours=1)
        self.end = self.start + timedelta(hours=1)
        self.bot = SimpleNamespace(send_message=AsyncMock(), send_photo=AsyncMock(),
                                   send_media_group=AsyncMock(return_value=[]))
        self.context = SimpleNamespace(
            user_data={}, bot=self.bot,
            application=SimpleNamespace(bot_data={
                'store': self.store, 'pool_chat_id': -100, 'chat_id': -200}))

    def draft(self):
        draft = {'key': 'draft-key', 'posts': [], 'pending': {},
                 'start': self.start, 'end': self.end}
        self.context.user_data.update(draft=draft, step='posts')
        return draft

    def origin(self, source_id=1, channel=-100):
        return MessageOriginChannel(datetime.now(UTC), Chat(channel, 'channel'),
                                    source_id)

    async def forward(self, source_id=1, group=None, photo=False, text='Forwarded'):
        fields = dict(chat_id=42, message_id=1000 + source_id,
                      text=None if photo else text,
                      photo=[SimpleNamespace(file_id=f'file-{source_id}')] if photo else [],
                      caption='caption' if photo else None, caption_entities=[],
                      entities=[], media_group_id=group,
                      forward_origin=self.origin(source_id), reply_text=AsyncMock())
        message = SimpleNamespace(**fields)
        await _message(SimpleNamespace(effective_message=message), self.context)
        return message

    async def callback(self, data):
        query = SimpleNamespace(data=data, answer=AsyncMock(),
                                edit_message_reply_markup=AsyncMock())
        await _callback(SimpleNamespace(callback_query=query,
                                       effective_chat=SimpleNamespace(id=42)),
                        self.context)
        return query

    def queue(self, source_ids, content=TEXT):
        """Create an active queued post owning one tracked pool source."""
        sid = self.store.create_schedule('-200', self.start, self.end, [
            {**content, 'source': {'chat_id': '-100',
                                   'message_ids': list(source_ids)}}])
        return self.store.get_posts(sid)[0]

    def snapshot(self):
        return {
            'assets': [(row['id'], row['source_chat'], row['source_ids'],
                        row['status'], row['revision'], row['dirty'])
                       for row in self.store.db.execute('SELECT * FROM assets ORDER BY id')],
            'schedules': [dict(row) for row in self.store.db.execute(
                'SELECT * FROM schedules ORDER BY id')],
            'notifications': self.store.db.execute(
                'SELECT count(*) FROM status_notifications').fetchone()[0],
        }

    def test_scheduled_source_query_detects_partial_overlap_same_channel(self):
        post = self.queue([100, 101], ALBUM)
        self.assertEqual(self.store.scheduled_source_ids(-100, [101, 102]), {101})
        self.assertEqual(self.store.scheduled_source_ids(-100, [99]), set())
        self.assertEqual(self.store.scheduled_source_ids(-200, [101]), set())
        self.assertEqual(self.store.scheduled_source_ids(
            -100, [101], exclude_post_id=post['id']), set())

    async def test_draft_forward_scheduled_source_rejected_and_read_only(self):
        draft = self.draft()
        queued = self.queue([10])
        # An unrelated standalone draft post must survive the rejection.
        draft['posts'].append({'kind': 'text', 'text': 'keep me', 'entities': [],
                               'media': []})
        before = self.snapshot()
        message = await self.forward(10)
        text = message.reply_text.call_args.args[0]
        self.assertIn('already scheduled', text)
        self.assertNotIn('published', text)
        self.assertEqual(draft['posts'][-1]['text'], 'keep me')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.get_posts(queued['schedule_id'])[0], queued)

    async def test_draft_forward_album_conflict_discards_collected_members(self):
        draft = self.draft()
        queued = self.queue([31])
        before = self.snapshot()
        first = await self.forward(30, group='album', photo=True)
        self.assertEqual(len(draft['posts']), 1)
        message = await self.forward(31, group='album', photo=True)
        self.assertIn('album was not added', message.reply_text.call_args.args[0])
        self.assertEqual(draft['posts'], [])
        self.assertEqual(draft['pending'], {})
        self.assertEqual(draft['album_posts'], {})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.get_posts(queued['schedule_id'])[0], queued)
        later = await self.forward(32, group='album', photo=True)
        self.assertIn('album was rejected', later.reply_text.call_args.args[0])
        self.assertIn('already scheduled', later.reply_text.call_args.args[0])
        self.assertEqual(draft['posts'], [])

    async def test_conflict_after_album_flush_removes_collected_album(self):
        draft = self.draft()
        self.queue([41])
        await self.forward(40, group='album', photo=True)
        await self.forward(42, group='album', photo=True)
        await asyncio.sleep(1.6)
        self.assertEqual(len(draft['posts']), 1)
        message = await self.forward(41, group='album', photo=True)
        self.assertIn('album was not added', message.reply_text.call_args.args[0])
        self.assertEqual(draft['posts'], [])
        self.assertEqual(draft['pending'], {})

    async def test_subset_and_regrouped_forwards_cannot_bypass_conflict(self):
        self.queue([50, 51], ALBUM)
        for source_id in (50, 51):
            with self.subTest(source_id=source_id):
                self.draft()
                message = await self.forward(source_id)
                self.assertIn('already scheduled', message.reply_text.call_args.args[0])
                self.assertEqual(self.context.user_data['draft']['posts'], [])

    async def test_replacement_preview_rejects_source_of_another_queued_post(self):
        old = self.queue([60])
        other = self.queue([61])
        await self.callback(f"post_replace:{old['id']}")
        replacement = self.context.user_data['replacement']
        before = self.snapshot()
        message = await self.forward(61)
        text = message.reply_text.call_args.args[0]
        self.assertIn('already scheduled', text)
        self.assertNotIn('published', text)
        self.assertIsNone(replacement['content'])
        self.assertIsNone(replacement['source'])
        self.assertEqual(self.store.get_posts(old['schedule_id'])[0], old)
        self.assertEqual(self.store.get_posts(other['schedule_id'])[0], other)
        self.assertEqual(self.snapshot(), before)

    async def test_replacement_preview_rejects_scheduled_album_as_whole(self):
        old = self.queue([62])
        self.queue([63])
        await self.callback(f"post_replace:{old['id']}")
        replacement = self.context.user_data['replacement']
        message = await self.forward(64, group='replacement-album', photo=True)
        self.assertEqual(len(replacement['pending']['replacement-album']['items']), 1)
        before = self.snapshot()
        message = await self.forward(63, group='replacement-album', photo=True)
        self.assertIn('album was not added', message.reply_text.call_args.args[0])
        self.assertIsNone(replacement['content'])
        self.assertIsNone(replacement['source'])
        self.assertEqual(replacement['pending'], {})
        self.assertEqual(self.snapshot(), before)
        later = await self.forward(65, group='replacement-album', photo=True)
        self.assertIn('album was rejected', later.reply_text.call_args.args[0])
        self.assertEqual(self.snapshot(), before)

    async def test_replacement_with_own_unpublished_source_is_allowed(self):
        old = self.queue([70])
        await self.callback(f"post_replace:{old['id']}")
        replacement = self.context.user_data['replacement']
        message = await self.forward(70)
        self.assertIn('Replace with this forwarded post', message.reply_text.call_args.args[0])
        self.assertIsNotNone(replacement['content'])
        await self.callback(f"replace_yes:{replacement['key']}")
        self.assertIn('Post replaced', self.bot.send_message.call_args.args[1])
        result = self.store.get_posts(old['schedule_id'])[0]
        self.assertEqual((result['id'], result['due']), (old['id'], old['due']))
        self.assertEqual(result['content']['text'], 'Forwarded')
        self.assertEqual(self.store.asset_from_source(-100, 70)['status'], 'pending')

    async def test_commit_rejects_source_scheduled_after_forward_atomically(self):
        draft = self.draft()
        await self.forward(80)
        await self.forward(81)
        self.queue([81])
        before = self.snapshot()
        with patch('bot._permission', new_callable=AsyncMock, return_value=None):
            await self.callback('draft:draft-key:commit')
        self.assertIn('already scheduled', self.bot.send_message.call_args.args[1])
        self.assertEqual(self.snapshot(), before)
        self.assertIs(self.context.user_data['draft'], draft)

    async def test_commit_rechecks_partial_album_overlap(self):
        draft = self.draft()
        await self.forward(100)
        self.queue([100, 101], ALBUM)
        before = self.snapshot()
        with patch('bot._permission', new_callable=AsyncMock, return_value=None):
            await self.callback('draft:draft-key:commit')
        self.assertIn('already scheduled', self.bot.send_message.call_args.args[1])
        self.assertEqual(self.snapshot(), before)
        self.assertIn('draft', self.context.user_data)

    async def test_replacement_confirmation_rechecks_partial_overlap(self):
        old = self.queue([110])
        await self.callback(f"post_replace:{old['id']}")
        replacement = self.context.user_data['replacement']
        await self.forward(111)
        self.queue([111, 112], ALBUM)
        before = self.snapshot()
        await self.callback(f"replace_yes:{replacement['key']}")
        self.assertIn('already scheduled', self.bot.send_message.call_args.args[1])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.get_posts(old['schedule_id'])[0], old)
        self.assertIn('replacement', self.context.user_data)

    async def test_replacement_confirmation_rechecks_late_schedule_conflict(self):
        old = self.queue([90])
        await self.callback(f"post_replace:{old['id']}")
        replacement = self.context.user_data['replacement']
        await self.forward(91)
        self.queue([91])
        before = self.snapshot()
        await self.callback(f"replace_yes:{replacement['key']}")
        self.assertIn('already scheduled', self.bot.send_message.call_args.args[1])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.get_posts(old['schedule_id'])[0], old)
        self.assertIn('replacement', self.context.user_data)

    async def test_valid_forward_still_works(self):
        draft = self.draft()
        message = await self.forward(95)
        self.assertIn('Accepted pool forward', message.reply_text.call_args.args[0])
        self.assertEqual(len(draft['posts']), 1)
        self.assertEqual(self.store.assets(), [])


if __name__ == '__main__':
    unittest.main()
