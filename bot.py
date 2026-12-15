import discord
from discord.ext import commands, tasks
import atexit
import os
import asyncio
import yt_dlp
import tempfile
import uuid
import sys
import time
import socket
import aiohttp
from dotenv import load_dotenv
from flask import Flask
from threading import Thread

# PyNaCl is required for voice.
try:
    import nacl  # noqa: F401
except ImportError:
    print("PyNaCl is not installed, which is required for voice functionality.")
    print("Please install it with: pip install PyNaCl")
    sys.exit()

# Small web server to keep the bot alive (not needed if you host on a real server)
app = Flask('')


@app.route('/')
def home():
    return "Bot is running!"


def run():
    app.run(host='0.0.0.0', port=8080)


def keep_alive():
    t = Thread(target=run, daemon=True)
    t.start()


def run_bot():
    load_dotenv()
    TOKEN = os.getenv('TOKEN')
    if not TOKEN:
        raise ValueError("No token provided. Please set the 'TOKEN' environment variable.")

    cookies_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "youtube_cookies.txt")

    # Temp directory for downloads
    temp_dir = os.path.join(tempfile.gettempdir(), "discord_bot_audio")
    os.makedirs(temp_dir, exist_ok=True)
    print(f"Using temp directory: {temp_dir}")

    def cleanup_temp_files():
        try:
            for file in os.listdir(temp_dir):
                file_path = os.path.join(temp_dir, file)
                if os.path.isfile(file_path):
                    os.unlink(file_path)
        except Exception as e:
            print(f"Error cleaning temp directory: {e}")

    cleanup_temp_files()
    atexit.register(cleanup_temp_files)

    def cleanup_audio_files(output_file_base):
        prefix = os.path.basename(output_file_base) + "."
        try:
            files = os.listdir(temp_dir)
        except OSError as e:
            print(f"Error listing audio files for {output_file_base}: {e}")
            return

        for file in files:
            if file.startswith(prefix):
                file_path = os.path.join(temp_dir, file)
                if os.path.isfile(file_path):
                    try:
                        os.unlink(file_path)
                        print(f"Deleted temporary audio file: {file_path}")
                    except OSError as e:
                        print(f"Error deleting audio file {file_path}: {e}")

    class TempFileAudioSource(discord.PCMVolumeTransformer):
        def __init__(self, source, output_file_base):
            super().__init__(source, volume=0.15)
            self.output_file_base = output_file_base

        def cleanup(self):
            try:
                super().cleanup()
            finally:
                cleanup_audio_files(self.output_file_base)

    class QueueItem:
        def __init__(self, link):
            self.link = link
            self.url = None
            self.title = None
            self.audio_path = None
            self.prefetch_task = None
            self.removed = False
            self.active = False

    intents = discord.Intents.default()
    intents.message_content = True
    intents.voice_states = True
    client = commands.Bot(command_prefix=".", intents=intents)
    client.remove_command('help')

    queues = {}
    currently_playing = {}
    play_locks = {}
    pending_queue_items = {}
    PREFETCH_COUNT = 2
    prefetch_semaphore = asyncio.Semaphore(1)
    youtube_base_url = 'https://www.youtube.com/'
    youtube_watch_url = youtube_base_url + 'watch?v='

    # Path to ffmpeg executable (update if yours is elsewhere)
    ffmpeg_path = "C:\\ffmpeg\\bin\\ffmpeg.exe"

    voice_connect_cooldown = {}
    compatibility_mode = {}

    # ------------------------------------------------------------------
    # Voice connection helper
    # ------------------------------------------------------------------
    async def safe_voice_connect(channel, timeout=30.0):
        """Connect to a voice channel with cleanup and internal retries."""
        last_error = None
        for attempt in range(3):
            try:
                existing_voice = discord.utils.get(client.voice_clients, guild=channel.guild)
                if existing_voice:
                    try:
                        await existing_voice.disconnect(force=True)
                        await asyncio.sleep(1)
                    except Exception as e:
                        print(f"Error during cleanup: {e}")

                await asyncio.sleep(3.0)

                voice_client = await channel.connect(timeout=timeout, reconnect=False, self_deaf=True)
                return voice_client, None

            except asyncio.TimeoutError:
                last_error = "Connection timed out."
                print(f"Connection attempt {attempt + 1} timed out.")
            except discord.ClientException as e:
                last_error = f"Discord client error: {e}"
                print(f"Connection attempt {attempt + 1} error: {e}")
            except discord.errors.ConnectionClosed as e:
                last_error = f"Connection closed (Code {e.code})."
                print(f"Connection attempt {attempt + 1} failed with code {e.code}.")
                await asyncio.sleep(5)
            except Exception as e:
                last_error = f"Error connecting: {e}"
                print(f"Connection attempt {attempt + 1} error: {e}")
                await asyncio.sleep(2)

        return None, last_error

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    @client.event
    async def on_ready():
        print(f'{client.user} is now jamming')
        print("---")
        print("INFO: If you get voice errors (like 4006), try '.compatibilitymode on'.")
        print("---")
        if not check_voice_activity.is_running():
            check_voice_activity.start()

    @client.event
    async def on_voice_state_update(member, before, after):
        if member.id == client.user.id:
            if before.channel is not None and after.channel is None:
                guild_id = before.channel.guild.id
                print(f"Bot was disconnected from voice channel in guild {guild_id}.")
                if guild_id in queues:
                    clear_queue_items(guild_id)
                    print(f"Cleared queue for guild {guild_id}.")

    # ------------------------------------------------------------------
    # Audio download
    # ------------------------------------------------------------------
    class AudioExtractor:

        @staticmethod
        async def get_audio_url(url, ctx):
            """Download audio to a local file and return (path, title)."""
            try:
                return await AudioExtractor.download_and_get_path(url, ctx, cookies_path)
            except Exception as e:
                print(f"Fatal download error: {e}")
                await ctx.send(f"❌ I couldn't get the song. The error was: `{str(e)[:150]}`")
                raise

        @staticmethod
        async def download_and_get_path(url, ctx, cookies_file, notify=True):
            """
            Download a song with yt-dlp and return (local_file_path, title).
            No forced player_client settings: yt-dlp picks the right clients itself.
            Requires an up-to-date yt-dlp and a JS runtime (Deno) installed.
            """
            unique_id = str(uuid.uuid4())
            output_file_base = os.path.join(temp_dir, unique_id)

            if notify:
                await ctx.send("⏳ **Downloading...** This may take a moment.")

            ydl_opts = {
                'format': 'bestaudio/best',
                'outtmpl': output_file_base + '.%(ext)s',
                'postprocessors': [{
                    'key': 'FFmpegExtractAudio',
                    'preferredcodec': 'mp3',
                    'preferredquality': '192',
                }],
                'ffmpeg_location': os.path.dirname(ffmpeg_path),
                'noplaylist': True,
                'quiet': False,
                'no_warnings': False,
            }

            if os.path.exists(cookies_file):
                print("Found cookies file, using it for download.")
                ydl_opts['cookiefile'] = cookies_file
            else:
                print("No cookies file found. Downloads may be less reliable.")

            def download_audio():
                try:
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        info = ydl.extract_info(url, download=True)
                        if 'entries' in info:
                            info = info['entries'][0]
                except Exception:
                    cleanup_audio_files(output_file_base)
                    raise
                return info.get('title', 'Unknown'), output_file_base + '.mp3'

            title, output_file = await asyncio.get_running_loop().run_in_executor(None, download_audio)

            if os.path.exists(output_file) and os.path.getsize(output_file) > 1000:
                print(f"Downloaded: {output_file} ({os.path.getsize(output_file)} bytes)")
                if notify:
                    try:
                        await ctx.send("✅ **Download complete!**")
                    except Exception:
                        cleanup_audio_files(output_file_base)
                        raise
                return output_file, title
            else:
                cleanup_audio_files(output_file_base)
                raise FileNotFoundError(f"Downloaded file not found or was empty for {url}")

    async def resolve_link(ctx, link, notify=True):
        """Turn a link or search query into (url, title)."""
        if link.startswith("https://youtu.be/"):
            video_id = link.split('/')[-1].split('?')[0]
            link = youtube_watch_url + video_id

        if youtube_base_url not in link:
            if notify:
                await ctx.send(f"🔍 Searching for: `{link}`")

            ytdl = yt_dlp.YoutubeDL({
                "default_search": "ytsearch",
                "noplaylist": True,
                "quiet": True,
                "extract_flat": True,
            })

            try:
                data = await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda: ytdl.extract_info(f"ytsearch:{link}", download=False)
                )

                if not data or 'entries' not in data or not data['entries']:
                    if notify:
                        await ctx.send("❌ No results found for your search.")
                    return None, None

                video_id = data['entries'][0]['id']
                title = data['entries'][0].get('title', 'Unknown')
                url = youtube_watch_url + video_id
                if notify:
                    await ctx.send(f"✅ Found: {title}")
                return url, title
            except Exception as e:
                print(f"Search error: {e}")
                if notify:
                    await ctx.send(f"❌ Error during search: {str(e)[:100]}...")
                return None, None

        return link, None

    async def prefetch_queue_item(ctx, guild_id, item):
        async with prefetch_semaphore:
            if item.removed or (item not in queues.get(guild_id, []) and not item.active):
                return

            try:
                url, title = await resolve_link(ctx, item.link, notify=False)
                if not url or item.removed:
                    return

                audio_path, downloaded_title = await AudioExtractor.download_and_get_path(
                    url,
                    ctx,
                    cookies_path,
                    notify=False,
                )

                if item.removed or (item not in queues.get(guild_id, []) and not item.active):
                    cleanup_audio_files(os.path.splitext(audio_path)[0])
                    return

                item.url = url
                item.title = title or downloaded_title
                item.audio_path = audio_path
                print(f"Prefetched queued audio: {audio_path}")
            except Exception as e:
                print(f"Could not prefetch queued song {item.link}: {e}")

    def prefetch_queue(guild_id, ctx):
        if compatibility_mode.get(guild_id, False):
            return

        for item in queues.get(guild_id, [])[:PREFETCH_COUNT]:
            if item.prefetch_task is None:
                item.prefetch_task = asyncio.create_task(
                    prefetch_queue_item(ctx, guild_id, item)
                )

    def clear_queue_items(guild_id):
        items = queues.get(guild_id, [])
        items_to_clear = list(items)
        items.clear()

        pending_item = pending_queue_items.get(guild_id)
        if pending_item is not None:
            items_to_clear.append(pending_item)

        for item in items_to_clear:
            item.removed = True
            if item.audio_path:
                cleanup_audio_files(os.path.splitext(item.audio_path)[0])
                item.audio_path = None

    # ------------------------------------------------------------------
    # Playback
    # ------------------------------------------------------------------
    async def play_audio(ctx, url, title=None, audio_path=None):
        guild_id = ctx.guild.id
        voice_client = discord.utils.get(client.voice_clients, guild=ctx.guild)

        if not voice_client or not voice_client.is_connected():
            await ctx.send("❌ Lost voice connection before playback. Please try again.")
            if audio_path:
                cleanup_audio_files(os.path.splitext(audio_path)[0])
            clear_queue_items(guild_id)
            return

        # Download step: if it fails, skip to the next song instead of disconnecting
        if audio_path is None:
            try:
                audio_path, audio_title = await AudioExtractor.get_audio_url(url, ctx)
            except Exception:
                asyncio.create_task(play_next(ctx))
                return
            title = title or audio_title

        source = None
        playback_started = False
        try:
            print(f"Playing local file: {audio_path}")

            source = discord.FFmpegPCMAudio(
                audio_path,
                executable=ffmpeg_path,
                options='-vn'
            )

            def after_playing(error):
                if error:
                    print(f"Playback error: {error}")
                asyncio.run_coroutine_threadsafe(play_next(ctx), client.loop)

            source = TempFileAudioSource(source, os.path.splitext(audio_path)[0])
            voice_client.play(source, after=after_playing)
            playback_started = True
            await ctx.send(f"▶️ Now playing: **{title}**")

        except Exception as e:
            print(f"Error in play_audio: {e}")
            if not playback_started:
                if source is not None:
                    try:
                        source.cleanup()
                    except Exception as cleanup_error:
                        print(f"Error closing audio source: {cleanup_error}")
                cleanup_audio_files(os.path.splitext(audio_path)[0])
            await handle_playback_error(ctx, e)

    async def handle_playback_error(ctx, error):
        """Disconnect on a real playback error to prevent loops."""
        guild_id = ctx.guild.id

        await ctx.send(
            f"❌ **A playback error occurred:** `{str(error)[:100]}`\n"
            "Disconnecting from the voice channel. Please try again in a moment."
        )

        if guild_id in currently_playing:
            del currently_playing[guild_id]

        voice_client = discord.utils.get(client.voice_clients, guild=ctx.guild)
        if voice_client and voice_client.is_connected():
            await voice_client.disconnect()

    async def play_next(ctx):
        """Play the next song in the queue, if any."""
        guild_id = ctx.guild.id

        if guild_id in compatibility_mode and compatibility_mode[guild_id]:
            if guild_id in queues and queues[guild_id]:
                next_item = queues[guild_id].pop(0)
                await ctx.send("▶️ Processing next song in compatibility queue...")
                await play(ctx, link=next_item.link)
            else:
                await ctx.send("✅ Compatibility queue finished.")
                if guild_id in currently_playing:
                    del currently_playing[guild_id]
            return

        lock = play_locks.get(guild_id)
        if lock is None:
            lock = play_locks[guild_id] = asyncio.Lock()

        async with lock:
            voice_client = discord.utils.get(client.voice_clients, guild=ctx.guild)
            if not voice_client or not voice_client.is_connected() or voice_client.is_playing() or voice_client.is_paused():
                return

            try:
                if guild_id in queues and queues[guild_id]:
                    item = queues[guild_id].pop(0)
                    item.active = True
                    pending_queue_items[guild_id] = item
                    prefetch_queue(guild_id, ctx)

                    try:
                        if item.prefetch_task is not None:
                            if not item.prefetch_task.done():
                                await ctx.send("⏳ Preparing the next queued song...")
                            await item.prefetch_task

                        if item.removed:
                            return

                        if item.audio_path and os.path.exists(item.audio_path):
                            url = item.url or item.link
                            title = item.title
                            audio_path = item.audio_path
                        else:
                            url, title = await resolve_link(ctx, item.link)
                            if not url:
                                asyncio.create_task(play_next(ctx))
                                return
                            if item.removed:
                                return

                            audio_path, downloaded_title = await AudioExtractor.get_audio_url(url, ctx)
                            title = title or downloaded_title

                        if item.removed:
                            cleanup_audio_files(os.path.splitext(audio_path)[0])
                            return

                        pending_queue_items.pop(guild_id, None)
                        await play_audio(ctx, url, title=title, audio_path=audio_path)
                    finally:
                        if pending_queue_items.get(guild_id) is item:
                            pending_queue_items.pop(guild_id, None)
                else:
                    await ctx.send("Queue is empty. Add more songs with `.play [link/search]`")
                    await ctx.send("Bot will automatically disconnect when left alone in the channel.")
            except Exception as e:
                print(f"Error in play_next: {e}")

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    async def process_play_command(ctx, *, link):
        try:
            guild_id = ctx.guild.id

            # ---------------- Compatibility mode ----------------
            if guild_id in compatibility_mode and compatibility_mode[guild_id]:
                await ctx.send("🔧 Using compatibility mode...")

                if not ctx.author.voice or not ctx.author.voice.channel:
                    await ctx.send("❌ You still need to be in a voice channel to use this command.")
                    return

                if guild_id not in queues:
                    queues[guild_id] = []

                if guild_id in currently_playing and currently_playing[guild_id].get('is_playing'):
                    queues[guild_id].append(QueueItem(link))
                    await ctx.send(f"➕ Added to compatibility queue: `{link}`")
                    return

                await ctx.send("📥 Downloading audio for compatibility mode...")
                try:
                    url, title = await resolve_link(ctx, link)
                    if not url:
                        return

                    audio_path, file_title = await AudioExtractor.download_and_get_path(url, ctx, cookies_path)
                    title = title or file_title

                    await ctx.send(
                        "📱 **Compatibility Mode is ON.**\n"
                        "The bot will not join your voice channel.\n\n"
                        f"Here is the audio file for **{title}**.\n"
                        "**⬇️ Download it and play it on your own device.**"
                    )

                    file_size_mb = os.path.getsize(audio_path) / (1024 * 1024)
                    if file_size_mb > 8.0:
                        await ctx.send(f"⚠️ Audio file is too large ({file_size_mb:.1f}MB) to upload. Try a shorter song.")
                        os.unlink(audio_path)
                        if guild_id in currently_playing:
                            del currently_playing[guild_id]
                        await play_next(ctx)
                        return

                    await ctx.send(file=discord.File(audio_path))
                    os.unlink(audio_path)

                    currently_playing[guild_id] = {'is_playing': True, 'title': title}

                except Exception as e:
                    await ctx.send(f"❌ Compatibility mode failed: {str(e)[:100]}...")
                    if guild_id in currently_playing:
                        del currently_playing[guild_id]

                return

            # ---------------- Normal voice mode ----------------
            if not ctx.author.voice or not ctx.author.voice.channel:
                await ctx.send("❌ You need to be in a voice channel to use this command.")
                return

            voice_channel = ctx.author.voice.channel
            voice_client = discord.utils.get(client.voice_clients, guild=ctx.guild)

            # Circuit breaker against rapid reconnects
            cooldown = voice_connect_cooldown.get(ctx.guild.id, 0)
            now = asyncio.get_running_loop().time()
            if cooldown > now:
                remaining = int(cooldown - now)
                await ctx.send(f"⚠️ Voice connection cooldown active. Please wait {remaining} seconds.")
                return

            if voice_client and voice_client.is_connected():
                if voice_client.channel != voice_channel:
                    await voice_client.move_to(voice_channel)
                    await ctx.send(f"➡️ Moved to {voice_channel.name}")
            else:
                perms = voice_channel.permissions_for(ctx.guild.me)
                if not perms.connect:
                    await ctx.send(f"❌ I don't have permission to **connect** to `{voice_channel.name}`.")
                    return
                if not perms.speak:
                    await ctx.send(f"❌ I don't have permission to **speak** in `{voice_channel.name}`.")
                    return

                await ctx.send(f"🔄 Connecting to {voice_channel.name}...")
                voice_client, error = await safe_voice_connect(voice_channel, timeout=15.0)

                if error:
                    voice_connect_cooldown[ctx.guild.id] = asyncio.get_running_loop().time() + 30
                    await ctx.send(
                        f"❌ **Connection failed:** `{error}`\n"
                        "If this keeps happening, try compatibility mode: `.compatibilitymode on`"
                    )
                    return
                else:
                    await ctx.send(f"👋 Joined {voice_channel.name}")

            if not voice_client or not voice_client.is_connected():
                voice_connect_cooldown[ctx.guild.id] = asyncio.get_running_loop().time() + 30
                await ctx.send("❌ Voice connection lost immediately after connecting. This suggests a network issue.")
                return

            if ctx.guild.id not in queues:
                queues[ctx.guild.id] = []

            if voice_client.is_playing() or voice_client.is_paused() or queues[ctx.guild.id]:
                queues[ctx.guild.id].append(QueueItem(link))
                prefetch_queue(ctx.guild.id, ctx)
                await ctx.send(f"➕ Added to queue: `{link}`")
                return

            url, title = await resolve_link(ctx, link)
            if not url:
                return

            await play_audio(ctx, url, title=title)

        except Exception as e:
            print(f"Error in play command: {e}")
            await ctx.send(f'❌ An unexpected error occurred: {str(e)[:100]}...')

    @client.command(name="play")
    async def play(ctx, *, link):
        guild_id = ctx.guild.id
        if guild_id in compatibility_mode and compatibility_mode[guild_id]:
            await process_play_command(ctx, link=link)
            return

        lock = play_locks.get(guild_id)
        if lock is None:
            lock = play_locks[guild_id] = asyncio.Lock()

        async with lock:
            await process_play_command(ctx, link=link)

    @client.command(name="clear_queue")
    async def clear_queue(ctx):
        if ctx.guild.id in queues:
            clear_queue_items(ctx.guild.id)
            await ctx.send("🗑️ Queue cleared!")
        else:
            await ctx.send("ℹ️ There is no queue to clear")

    @client.command(name="queue")
    async def view_queue(ctx):
        """View the current queue of songs"""
        if ctx.guild.id not in queues or not queues[ctx.guild.id]:
            await ctx.send("ℹ️ The queue is empty.")
            return

        queue_msg = "📋 **Current Queue:**\n"
        for i, item in enumerate(queues[ctx.guild.id], 1):
            link = item.link
            if youtube_base_url in link:
                video_id = link.split('=')[-1]
                queue_msg += f"{i}. https://youtu.be/{video_id}"
            else:
                queue_msg += f"{i}. {link}"
            if item.audio_path and os.path.exists(item.audio_path):
                queue_msg += " ✅ ready"
            queue_msg += "\n"

        if len(queue_msg) > 1900:
            queue_msg = queue_msg[:1900] + "...\n(Queue too long to display fully)"

        await ctx.send(queue_msg)

    @client.command(name="pause")
    async def pause(ctx):
        guild_id = ctx.guild.id
        if guild_id in compatibility_mode and compatibility_mode[guild_id]:
            await ctx.send("ℹ️ Pause is not available in compatibility mode.")
            return
        voice_client = discord.utils.get(client.voice_clients, guild=ctx.guild)
        try:
            if voice_client and voice_client.is_playing():
                voice_client.pause()
                await ctx.send("⏸️ Paused playback.")
            else:
                await ctx.send("ℹ️ Nothing is playing right now.")
        except Exception as e:
            print(f"Error in pause: {e}")
            await ctx.send("❌ Error pausing playback.")

    @client.command(name="resume")
    async def resume(ctx):
        guild_id = ctx.guild.id
        if guild_id in compatibility_mode and compatibility_mode[guild_id]:
            await ctx.send("ℹ️ Resume is not available in compatibility mode.")
            return
        voice_client = discord.utils.get(client.voice_clients, guild=ctx.guild)
        try:
            if voice_client and voice_client.is_paused():
                voice_client.resume()
                await ctx.send("▶️ Resumed playback.")
            else:
                await ctx.send("ℹ️ Nothing is paused right now.")
        except Exception as e:
            print(f"Error in resume: {e}")
            await ctx.send("❌ Error resuming playback.")

    @client.command(name="stop")
    async def stop(ctx):
        guild_id = ctx.guild.id
        if guild_id in compatibility_mode and compatibility_mode[guild_id]:
            clear_queue_items(guild_id)
            if guild_id in currently_playing:
                del currently_playing[guild_id]
            await ctx.send("⏹️ Stopped and cleared compatibility queue.")
            return
        voice_client = discord.utils.get(client.voice_clients, guild=ctx.guild)
        try:
            if voice_client and (voice_client.is_playing() or voice_client.is_paused()):
                clear_queue_items(guild_id)
                voice_client.stop()
                await ctx.send("⏹️ Stopped playback and cleared the queue.")
            elif guild_id in pending_queue_items or queues.get(guild_id):
                clear_queue_items(guild_id)
                await ctx.send("⏹️ Stopped preparing songs and cleared the queue.")
            else:
                await ctx.send("ℹ️ Nothing is playing right now.")
        except Exception as e:
            print(f"Error in stop: {e}")
            await ctx.send("❌ Error stopping playback.")

    @client.command(name="leave")
    async def leave(ctx):
        guild_id = ctx.guild.id
        if guild_id in compatibility_mode and compatibility_mode[guild_id]:
            clear_queue_items(guild_id)
            if guild_id in currently_playing:
                del currently_playing[guild_id]
            await ctx.send("👋 Cleared compatibility queue. I was never in a voice channel.")
            return
        voice_client = discord.utils.get(client.voice_clients, guild=ctx.guild)
        try:
            if voice_client and voice_client.is_connected():
                clear_queue_items(guild_id)
                await voice_client.disconnect()
                await ctx.send("👋 Disconnected from voice channel.")
            else:
                await ctx.send("ℹ️ I'm not connected to a voice channel.")
        except Exception as e:
            print(f"Error in leave: {e}")
            await ctx.send(f"❌ Error disconnecting: {str(e)[:100]}...")

    @client.command(name="skip")
    async def skip(ctx):
        guild_id = ctx.guild.id
        if guild_id in compatibility_mode and compatibility_mode[guild_id]:
            await ctx.send("⏭️ Skipped compatibility track.")
            if guild_id in currently_playing:
                del currently_playing[guild_id]
            await play_next(ctx)
            return
        voice_client = discord.utils.get(client.voice_clients, guild=ctx.guild)
        try:
            if voice_client and voice_client.is_playing():
                voice_client.stop()  # the 'after' callback triggers play_next
                await ctx.send("⏭️ Skipped the current song.")
            elif guild_id in pending_queue_items:
                item = pending_queue_items[guild_id]
                item.removed = True
                if item.audio_path:
                    cleanup_audio_files(os.path.splitext(item.audio_path)[0])
                    item.audio_path = None
                asyncio.create_task(play_next(ctx))
                await ctx.send("⏭️ Skipped the song that was still preparing.")
            else:
                await ctx.send("ℹ️ Nothing is playing right now.")
        except Exception as e:
            print(f"Error skipping the song: {e}")
            await ctx.send('❌ Error skipping the song.')

    @client.command(name="ping")
    async def ping(ctx):
        """Checks the bot's latency to Discord's gateway."""
        latency = client.latency * 1000
        await ctx.send(f"Pong! 🏓\nGateway Latency: `{latency:.2f}ms`")

    @client.command(name="help")
    async def help_command(ctx):
        """Shows this help message."""
        embed = discord.Embed(
            title="Bot Help & Instructions",
            description="Here's how to use the music bot.",
            color=discord.Color.blue()
        )

        embed.add_field(
            name="🎵 Core Commands",
            value="`.play <song name or URL>`: Plays a song or adds it to the queue.\n"
                  "`.skip`: Skips the current song.\n"
                  "`.pause` / `.resume`: Pause or resume playback.\n"
                  "`.stop`: Stops playback and clears the queue.\n"
                  "`.leave`: Disconnects the bot from the voice channel.\n"
                  "`.queue`: Shows the current song queue.",
            inline=False
        )

        embed.add_field(
            name="⚙️ Modes & Utilities",
            value="`.status`: Shows the current mode of the bot.\n"
                  "`.compatibilitymode [on/off]`: Toggles compatibility mode.\n"
                  "`.ping`: Checks the bot's latency.\n"
                  "`.diagnostics`: Runs network diagnostics.",
            inline=False
        )

        embed.add_field(
            name="⚠️ Compatibility Mode",
            value="If the bot can't join voice chat, turn this on with `.compatibilitymode on`.\n"
                  "The bot will send an MP3 file in the chat for you to download and play yourself.",
            inline=False
        )

        embed.set_footer(text="This bot is designed to be simple and robust.")
        await ctx.send(embed=embed)

    @client.command(name="status")
    async def status(ctx):
        """Shows the current operational mode of the bot for this server."""
        guild_id = ctx.guild.id

        comp_mode_status = "✅ ON" if compatibility_mode.get(guild_id) else "❌ OFF"

        embed = discord.Embed(
            title="Bot Status",
            description=f"Current configuration for **{ctx.guild.name}**.",
            color=discord.Color.green() if "ON" in comp_mode_status else discord.Color.orange()
        )

        embed.add_field(
            name="Compatibility Mode",
            value=f"**{comp_mode_status}**\n*If ON, the bot sends audio as files.*",
            inline=False
        )

        embed.set_footer(text="Use '.compatibilitymode on' if you have connection problems.")
        await ctx.send(embed=embed)

    @client.command(name="compatibilitymode")
    async def compatibility_mode_cmd(ctx, mode=None):
        """Usage: .compatibilitymode [on/off]. Avoids joining voice entirely."""
        guild_id = ctx.guild.id

        if mode is None:
            status_text = "enabled" if compatibility_mode.get(guild_id) else "disabled"
            await ctx.send(f"Compatibility mode is currently **{status_text}** for this server.")
            return

        if mode.lower() in ["on", "enable", "true", "1", "yes"]:
            compatibility_mode[guild_id] = True
            if guild_id in voice_connect_cooldown:
                del voice_connect_cooldown[guild_id]

            await ctx.send(
                "⚠️ **COMPATIBILITY MODE ENABLED**\n"
                "The bot will **NO LONGER** join voice channels.\n"
                "It will download songs and send them as files in this chat."
            )
        elif mode.lower() in ["off", "disable", "false", "0", "no"]:
            compatibility_mode[guild_id] = False
            await ctx.send("✅ Compatibility mode **disabled**.")
        else:
            await ctx.send("❌ Invalid option. Use 'on' or 'off'.")

    @client.command(name="diagnostics")
    async def diagnostics(ctx):
        """Run network and permission diagnostics."""
        try:
            latency = client.latency * 1000
            latency_status = "✅ Good" if latency < 200 else "⚠️ High" if latency < 500 else "❌ Poor"

            perms_status = "N/A (Not in a voice channel)"
            voice_perms = []
            channel_region = "N/A"
            if ctx.author.voice and ctx.author.voice.channel:
                channel = ctx.author.voice.channel
                channel_region = str(channel.rtc_region) if channel.rtc_region else "Automatic"
                perms = channel.permissions_for(ctx.guild.me)
                voice_perms = [
                    f"Connect: {'✅' if perms.connect else '❌'}",
                    f"Speak: {'✅' if perms.speak else '❌'}",
                    f"Priority Speaker: {'✅' if perms.priority_speaker else '❌'}"
                ]
                perms_status = "✅ All permissions" if perms.connect and perms.speak else "❌ Missing permissions"

            voice_client = discord.utils.get(client.voice_clients, guild=ctx.guild)
            voice_status = "❌ Not connected"
            if voice_client:
                if voice_client.is_connected():
                    voice_status = "✅ Connected"
                    if voice_client.is_playing():
                        voice_status += " (Playing)"
                    elif voice_client.is_paused():
                        voice_status += " (Paused)"
                else:
                    voice_status = "⚠️ Client exists but not connected"

            try:
                async with aiohttp.ClientSession() as session:
                    start_time = time.time()
                    async with session.get('https://discord.media', timeout=aiohttp.ClientTimeout(total=5)):
                        media_latency = (time.time() - start_time) * 1000
                        media_status = f"✅ {media_latency:.0f}ms" if media_latency < 300 else f"⚠️ {media_latency:.0f}ms (High)"
            except Exception as e:
                media_status = f"❌ Failed: {str(e)[:50]}..."

            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.settimeout(1)
                sock.sendto(b"TEST", ("discord.media", 50000))
                sock.close()
                udp_status = "✅ UDP sending appears to work"
            except Exception as e:
                udp_status = f"❌ UDP test failed: {str(e)[:50]}..."

            info = [
                f"**Gateway Latency:** {latency:.2f}ms ({latency_status})",
                f"**Discord Media Latency:** {media_status}",
                f"**UDP Connectivity:** {udp_status}",
                f"**Voice Client Status:** {voice_status}",
                f"**Current Voice Region:** {channel_region}",
                f"**Permission Status:** {perms_status}",
            ]
            if voice_perms:
                info.append("**Voice Permissions:**\n" + "\n".join(voice_perms))
            info += [
                f"**Compatibility Mode:** {'Enabled' if compatibility_mode.get(ctx.guild.id) else 'Disabled'}",
                f"**Python Version:** {sys.version.split()[0]}",
                f"**Discord.py Version:** {discord.__version__}",
                f"**yt-dlp Version:** {yt_dlp.version.__version__}",
                f"**Platform:** {sys.platform}",
            ]

            embed = discord.Embed(
                title="Bot Diagnostics",
                description="\n\n".join(info),
                color=discord.Color.blue()
            )
            await ctx.send(embed=embed)

        except Exception as e:
            await ctx.send(f"Error running diagnostics: {e}")

    @tasks.loop(seconds=300)
    async def check_voice_activity():
        """Disconnect if the bot is alone in a voice channel."""    
        try:
            for vc in client.voice_clients:
                if vc.is_playing():
                    continue
                if len(vc.channel.members) == 1:
                    print(f"Bot is alone in {vc.channel}. Disconnecting.")
                    if vc.guild.id in queues:
                        clear_queue_items(vc.guild.id)
                    await vc.disconnect()
        except Exception as e:
            print(f"Error in check_voice_activity: {e}")

    client.run(TOKEN)


if __name__ == "__main__":
    keep_alive()
    run_bot()
    