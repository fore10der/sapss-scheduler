import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Chat, MessageEntity, MessageOriginChannel

from bot import _callback, _message
from storage import Store

UTC = timezone.utc
TEXT = {'kind': 'text', 'text': 'Original', 'entities': []}


class ComposeModeTests(unittest.IsolatedAsyncioTestCase):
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

    def draft(self, step='posts', posts=None):
        draft = {'key': 'draft-key', 'posts': posts or [], 'pending': {},
                 'start': self.start, 'end': self.end}
        self.context.user_data.update(draft=draft, step=step)
        return draft

    def origin(self, source_id=1, chat_id=-100):
        return MessageOriginChannel(datetime.now(UTC), Chat(chat_id, 'channel'), source_id)

    async def message(self, message_id=1, text=None, photo=None, caption=None,
                      caption_entities=None, group=None, forward_origin=None):
        fields = dict(chat_id=42, message_id=message_id, text=text,
                      photo=[] if photo is None else [SimpleNamespace(file_id=photo)],
                      entities=[], caption=caption,
                      caption_entities=caption_entities or [],
                      media_group_id=group, forward_origin=forward_origin,
                      reply_text=AsyncMock())
        message = SimpleNamespace(**fields)
        await _message(SimpleNamespace(effective_message=message), self.context)
        return message

    async def callback(self, data):
        query = SimpleNamespace(data=data, answer=AsyncMock(),
                                edit_message_reply_markup=AsyncMock())
        await _callback(SimpleNamespace(callback_query=query,
                                       effective_chat=SimpleNamespace(id=42)), self.context)
        return query

    async def commit(self):
        with patch('bot._permission', new_callable=AsyncMock, return_value=None):
            await self.callback('draft:draft-key:commit')

    def queue(self, source_ids, content=TEXT):
        sid = self.store.create_schedule('-200', self.start, self.end, [
            {**content, 'source': {'chat_id': '-100',
                                   'message_ids': list(source_ids)}}])
        return self.store.get_posts(sid)[0]

    def publish(self, source_ids, content=TEXT):
        aid = self.store.add_asset(-100, source_ids, content)
        sid = self.store.create_schedule(
            '-200', self.start, self.end, [self.store.asset_content(aid)])
        post = self.store.get_posts(sid)[0]
        with self.store.db:
            self.store.db.execute(
                'UPDATE posts SET due=? WHERE id=?',
                ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), post['id']))
        self.store.finish(self.store.claim()['id'])
        return aid

    async def compose(self):
        message = await self.message(text='/compose')
        self.assertIn('Compose mode is on', message.reply_text.call_args.args[0])
        return message

    async def test_compose_requires_post_collection_stage(self):
        message = await self.message(text='/compose')
        self.assertIn('Start a schedule draft', message.reply_text.call_args.args[0])
        draft = self.draft(step='start')
        message = await self.message(text='/compose')
        self.assertIn('timestamps', message.reply_text.call_args.args[0])
        self.assertNotIn('compose', draft)
        self.context.user_data['step'] = 'posts'
        message = await self.message(text='/compose')
        self.assertEqual(draft['compose'], {'items': []})
        self.assertIn('Compose mode is on', message.reply_text.call_args.args[0])

    async def test_repeating_compose_preserves_photos_and_posts(self):
        draft = self.draft()
        await self.compose()
        await self.message(message_id=10, photo='a', caption='first')
        message = await self.message(text='/compose')
        self.assertIn('already active with 1 photo', message.reply_text.call_args.args[0])
        self.assertEqual(len(draft['compose']['items']), 1)
        self.assertEqual(draft['posts'], [])

    async def test_separate_photos_complete_as_one_ordered_album(self):
        draft = self.draft()
        await self.compose()
        entity = MessageEntity('bold', 0, 3)
        await self.message(message_id=12, photo='third', caption='Third')
        await self.message(message_id=10, photo='first', caption='First',
                           caption_entities=[entity])
        await self.message(message_id=11, photo='second')
        message = await self.message(text='/done')
        self.assertIn('added one album publication with 3 photos',
                      message.reply_text.call_args.args[0])
        self.assertNotIn('compose', draft)
        self.assertEqual(len(draft['posts']), 1)
        post = draft['posts'][0]
        self.assertEqual(post['kind'], 'album')
        self.assertEqual([item['file_id'] for item in post['media']],
                         ['first', 'second', 'third'])
        self.assertEqual([item['caption'] for item in post['media']],
                         ['First', '', 'Third'])
        self.assertEqual(post['media'][0]['caption_entities'], [entity.to_dict()])
        self.assertNotIn('source', post)

    async def test_individual_photos_and_incoming_album_combine(self):
        draft = self.draft()
        await self.compose()
        await self.message(message_id=22, photo='individual', caption='individual')
        await self.message(message_id=20, photo='album-one', group='g', caption='one')
        await self.message(message_id=21, photo='album-two', group='g', caption='two')
        await self.message(text='/done')
        media = draft['posts'][0]['media']
        self.assertEqual([item['file_id'] for item in media],
                         ['album-one', 'album-two', 'individual'])

    async def test_done_underflow_keeps_mode_and_adds_nothing(self):
        draft = self.draft()
        await self.compose()
        message = await self.message(text='/done')
        self.assertIn('at least 2', message.reply_text.call_args.args[0])
        self.assertIn('compose', draft)
        self.assertEqual(draft['posts'], [])
        await self.message(message_id=10, photo='a')
        message = await self.message(text='/done')
        self.assertIn('at least 2', message.reply_text.call_args.args[0])
        self.assertIn('compose', draft)
        self.assertEqual(draft['posts'], [])

    async def test_unsupported_content_keeps_collected_photos(self):
        draft = self.draft()
        await self.compose()
        await self.message(message_id=10, photo='a', caption='keep')
        message = await self.message(message_id=11, text='not a photo')
        self.assertIn('only photos', message.reply_text.call_args.args[0])
        self.assertIn('unchanged', message.reply_text.call_args.args[0])
        self.assertEqual(len(draft['compose']['items']), 1)
        await self.message(message_id=12, photo='b')
        await self.message(text='/done')
        self.assertEqual([item['file_id'] for item in draft['posts'][0]['media']],
                         ['a', 'b'])

    async def test_cancelcompose_keeps_draft_posts_and_cancel_draft_clears_it(self):
        draft = self.draft(posts=[dict(TEXT)])
        await self.compose()
        await self.message(message_id=10, photo='a')
        message = await self.message(text='/cancelcompose')
        self.assertIn('Composition discarded (1 photo', message.reply_text.call_args.args[0])
        self.assertNotIn('compose', draft)
        self.assertEqual(draft['posts'], [dict(TEXT)])
        await self.compose()
        await self.message(message_id=11, photo='b')
        await self.callback('draft:draft-key:cancel')
        self.assertNotIn('draft', self.context.user_data)
        self.assertEqual(self.store.list_schedules(), [])

    async def test_commit_is_blocked_while_composing(self):
        draft = self.draft()
        await self.compose()
        await self.message(message_id=10, photo='a')
        await self.message(message_id=11, photo='b')
        await self.commit()
        self.assertIn('composition is unfinished',
                      self.bot.send_message.call_args.args[1])
        self.assertEqual(self.store.list_schedules(), [])
        self.assertIn('compose', draft)

    async def test_done_does_not_append_publication_breaking_spacing(self):
        draft = self.draft(posts=[dict(TEXT), dict(TEXT)])
        draft['end'] = self.start + timedelta(minutes=1)
        await self.compose()
        await self.message(message_id=10, photo='a')
        await self.message(message_id=11, photo='b')
        message = await self.message(text='/done')
        self.assertIn('one minute apart', message.reply_text.call_args.args[0])
        self.assertIn('compose', draft)
        self.assertEqual(len(draft['posts']), 2)

    async def test_composition_is_capped_at_ten_and_ten_can_complete(self):
        draft = self.draft()
        await self.compose()
        for index in range(10):
            await self.message(message_id=10 + index, photo=f'p{index}')
        message = await self.message(message_id=30, photo='overflow')
        self.assertIn('at most 10', message.reply_text.call_args.args[0])
        self.assertEqual(len(draft['compose']['items']), 10)
        await self.message(text='/done')
        self.assertEqual(len(draft['posts']), 1)
        self.assertEqual(len(draft['posts'][0]['media']), 10)

    async def test_after_done_next_photo_is_a_normal_draft_post(self):
        draft = self.draft()
        await self.compose()
        await self.message(message_id=10, photo='a')
        await self.message(message_id=11, photo='b')
        await self.message(text='/done')
        await self.message(message_id=12, photo='normal', caption='normal')
        self.assertEqual(len(draft['posts']), 2)
        self.assertEqual(draft['posts'][1]['kind'], 'photo')
        self.assertEqual(draft['posts'][1]['media'][0]['file_id'], 'normal')

    async def test_mixed_uploads_and_pool_forwards_track_sources_and_marking(self):
        draft = self.draft()
        await self.compose()
        await self.message(message_id=1, photo='upload-a', caption='upload a')
        await self.message(message_id=2, photo='pool-50', caption='pool fifty',
                           forward_origin=self.origin(50))
        await self.message(message_id=3, photo='upload-b', caption='upload b')
        await self.message(message_id=4, photo='pool-40', caption='pool forty',
                           forward_origin=self.origin(40))
        await self.message(text='/done')
        post = draft['posts'][0]
        self.assertEqual(post['source'], {'chat_id': '-100', 'message_ids': [50, 40]})
        self.assertEqual([item['file_id'] for item in post['media']],
                         ['upload-a', 'pool-50', 'upload-b', 'pool-40'])
        self.assertEqual(self.store.assets(), [])
        await self.commit()
        sid = self.store.list_schedules()[0]['id']
        aid = self.store.asset_from_source(-100, 50)['id']
        asset = next(a for a in self.store.assets('pending') if a['id'] == aid)
        self.assertEqual(json.loads(asset['source_ids']), [40, 50])
        self.assertEqual([item['file_id'] for item in json.loads(asset['content'])['media']],
                         ['upload-a', 'pool-50', 'upload-b', 'pool-40'])
        scheduled = self.store.get_posts(sid)[0]
        self.assertEqual([item['file_id'] for item in scheduled['content']['media']],
                         ['upload-a', 'pool-50', 'upload-b', 'pool-40'])
        self.assertTrue(self.store.update_asset_content(-100, 40, {
            'kind': 'photo', 'media': [{
                'file_id': 'pool-40-edited', 'caption': 'edited',
                'caption_entities': []}]}))
        edited_asset = next(a for a in self.store.assets('pending') if a['id'] == aid)
        self.assertEqual(json.loads(edited_asset['content'])['media'][3],
                         {'file_id': 'pool-40-edited', 'caption': 'edited',
                          'caption_entities': [], 'source_id': 40})
        edited_post = self.store.get_posts(sid)[0]
        self.assertEqual(edited_post['content']['media'][3]['file_id'], 'pool-40-edited')
        self.assertEqual(edited_post['content']['media'][1]['file_id'], 'pool-50')
        with self.store.db:
            self.store.db.execute(
                'UPDATE posts SET due=? WHERE id=?',
                ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), scheduled['id']))
        claimed = self.store.claim()
        self.store.finish(claimed['id'])
        self.assertEqual(self.store.published_source_ids(-100, [40, 50]), {40, 50})
        jobs = {job['source_id']: job['payload']['media'][0]['file_id']
                for job in self.store.marking_jobs()}
        self.assertEqual(jobs, {40: 'pool-40-edited', 50: 'pool-50'})

    async def test_rejected_pool_sources_keep_composition(self):
        draft = self.draft()
        self.queue([70])
        self.publish([71])
        await self.compose()
        await self.message(message_id=1, photo='keep')
        cases = [
            (self.origin(70), 'already scheduled'),
            (self.origin(71), 'already published'),
            (self.origin(72, -999), 'not attributed'),
        ]
        for origin, expected in cases:
            with self.subTest(expected=expected):
                message = await self.message(message_id=2, photo='rejected',
                                             forward_origin=origin)
                self.assertIn(expected, message.reply_text.call_args.args[0])
                self.assertEqual(len(draft['compose']['items']), 1)
        await self.message(message_id=3, photo='accepted', forward_origin=self.origin(80))
        duplicate = await self.message(message_id=4, photo='duplicate',
                                       forward_origin=self.origin(80))
        self.assertIn('already in the draft', duplicate.reply_text.call_args.args[0])
        self.assertEqual(len(draft['compose']['items']), 2)
        self.assertEqual(self.store.assets(), [])

    async def test_cancelcompose_leaves_sources_unscheduled_and_commit_tracks(self):
        draft = self.draft()
        await self.compose()
        await self.message(message_id=1, photo='pool-90', forward_origin=self.origin(90))
        await self.message(text='/cancelcompose')
        self.assertEqual(self.store.assets(), [])
        self.assertEqual(self.store.list_schedules(), [])
        await self.compose()
        await self.message(message_id=2, photo='upload')
        await self.message(message_id=3, photo='pool-91', forward_origin=self.origin(91))
        await self.message(text='/done')
        await self.commit()
        self.assertEqual(self.store.asset_from_source(-100, 90), None)
        asset = self.store.asset_from_source(-100, 91)
        self.assertEqual(asset['status'], 'pending')
        self.assertEqual(json.loads(asset['source_ids']), [91])
        post = self.store.get_posts(self.store.list_schedules()[0]['id'])[0]
        self.assertEqual(post['content']['media'][1]['file_id'], 'pool-91')


if __name__ == '__main__':
    unittest.main()
