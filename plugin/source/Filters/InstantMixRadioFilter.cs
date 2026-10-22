using System;
using System.Collections.Generic;
using System.Linq;
using System.Net.Http;
using System.Net.Http.Json;
using System.Threading.Tasks;
using JellyMusicDiscovery.Services;
using Jellyfin.Data.Enums;
using MediaBrowser.Controller.Dto;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.Audio;
using MediaBrowser.Controller.Library;
using MediaBrowser.Model.Dto;
using MediaBrowser.Model.Querying;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.Extensions.Logging;

namespace JellyMusicDiscovery.Filters;

/// <summary>
/// Backs Jellyfin's built-in "Instant Mix" (every client has it in the item
/// menu) with YouTube Music's song radio from ytmusic-stream-server /radio.
/// Seeds: a song, an album (its first track), an artist, or any Discovery
/// stub. Radio tracks you already own come back as the real library item so
/// they play locally; the rest become stub tracks that stream by videoId.
/// Playlists and genres, or any failure, fall through to Jellyfin's own mix.
/// </summary>
public class InstantMixRadioFilter : IAsyncActionFilter
{
    private readonly DiscoveryItemCache _cache;
    private readonly LibraryRegistrar _registrar;
    private readonly IHttpClientFactory _httpFactory;
    private readonly ILibraryManager _library;
    private readonly IDtoService _dto;
    private readonly ILogger<InstantMixRadioFilter> _log;

    public InstantMixRadioFilter(DiscoveryItemCache cache, LibraryRegistrar registrar, IHttpClientFactory httpFactory,
        ILibraryManager library, IDtoService dto, ILogger<InstantMixRadioFilter> log)
    {
        _cache = cache;
        _registrar = registrar;
        _httpFactory = httpFactory;
        _library = library;
        _dto = dto;
        _log = log;
    }

    public async Task OnActionExecutionAsync(ActionExecutingContext ctx, ActionExecutionDelegate next)
    {
        try
        {
            var mix = await TryRadioAsync(ctx).ConfigureAwait(false);
            if (mix is not null)
            {
                ctx.Result = new ObjectResult(mix);
                return;
            }
        }
        catch (Exception ex)
        {
            _log.LogWarning(ex, "[mdiscover-radio] radio failed, falling back to Jellyfin's Instant Mix");
        }
        await next().ConfigureAwait(false);
    }

    private async Task<QueryResult<BaseItemDto>?> TryRadioAsync(ActionExecutingContext ctx)
    {
        var req = ctx.HttpContext.Request;
        if (!HttpMethods.IsGet(req.Method)
            || !(req.Path.Value ?? string.Empty).EndsWith("/InstantMix", StringComparison.OrdinalIgnoreCase))
            return null;
        var baseUrl = Plugin.Instance?.Configuration.YtMusicStreamServerUrl;
        if (string.IsNullOrWhiteSpace(baseUrl)) return null;

        // /Songs|Albums|Artists|Items|Playlists/{itemId}/InstantMix, or /Artists/InstantMix?id=
        var seedId = Arg<Guid>(ctx, "itemId") is { } g && g != Guid.Empty ? g : Arg<Guid>(ctx, "id") ?? Guid.Empty;
        var seed = Seed(seedId);
        if (seed is null) return null;

        var limit = Math.Clamp(Arg<int>(ctx, "limit") ?? 50, 1, 100);
        using var http = _httpFactory.CreateClient();
        http.Timeout = TimeSpan.FromSeconds(20);
        var radio = await http.GetFromJsonAsync<RadioResponse>(
            $"{baseUrl.TrimEnd('/')}/radio?{seed}&limit={limit}", ctx.HttpContext.RequestAborted).ConfigureAwait(false);
        if (radio?.Tracks is not { Count: > 0 }) return null;

        var items = new List<BaseItemDto>();
        int owned = 0;
        foreach (var t in radio.Tracks)
        {
            if (string.IsNullOrEmpty(t.VideoId)) continue;
            if (FindOwned(t) is { } local)
            {
                items.Add(_dto.GetBaseItemDto(local, new DtoOptions(true)));
                owned++;
                continue;
            }
            // same id as /mdiscover/as-track, so a track is one stub however it was found
            var id = DiscoveryManager.StubGuid("yt-track", t.VideoId);
            var entry = new DiscoveryItemCache.Entry
            {
                Kind = "track",
                Artist = t.Artist,
                AlbumName = t.Album,
                TrackTitle = t.Title,
                PrimaryImageUrl = t.Thumbnail,
                DurationSeconds = t.DurationSeconds,
                VideoId = t.VideoId,
            };
            _cache.Put(id, entry);
            _registrar.RegisterStubTrack(id, entry);
            items.Add(MusicItemDetailActionFilter.BuildDtoFromCache(id, entry));
        }

        _log.LogInformation("[mdiscover-radio] Instant Mix for {Seed}: {N} tracks ({Owned} from the library)",
            seed, items.Count, owned);
        return new QueryResult<BaseItemDto>(items);
    }

    // Query string for ytmusic-stream-server /radio, or null to leave the mix to Jellyfin.
    private string? Seed(Guid id)
    {
        if (id == Guid.Empty) return null;
        if (_cache.TryGet(id, out var e) && e is not null)
        {
            if (!string.IsNullOrEmpty(e.VideoId)) return "videoId=" + Uri.EscapeDataString(e.VideoId);
            return e.Kind switch
            {
                "track" => Q(e.Artist, e.TrackTitle),
                "album" or "artist" => Q(e.Artist, null),
                _ => null,
            };
        }
        return _library.GetItemById(id) switch
        {
            Audio a => Q(a.Artists?.FirstOrDefault(), a.Name),
            MusicAlbum al => al.Tracks.FirstOrDefault() is { } first
                ? Q(first.Artists?.FirstOrDefault() ?? al.AlbumArtist, first.Name)
                : Q(al.AlbumArtist, null),
            MusicArtist ar => Q(ar.Name, null),
            _ => null,
        };
    }

    private static string? Q(string? artist, string? title) =>
        string.IsNullOrEmpty(artist) && string.IsNullOrEmpty(title)
            ? null
            : $"artist={Uri.EscapeDataString(artist ?? string.Empty)}&title={Uri.EscapeDataString(title ?? string.Empty)}";

    // ponytail: exact (clean) title + one shared artist; transliterated or "feat."-mangled names stream instead.
    private BaseItem? FindOwned(RadioTrack t)
    {
        if (string.IsNullOrEmpty(t.Title) || string.IsNullOrEmpty(t.Artist)) return null;
        var artists = t.Artist.Split(", ");
        return _library.GetItemList(new InternalItemsQuery
            {
                IncludeItemTypes = new[] { BaseItemKind.Audio },
                Name = t.Title,
                Recursive = true,
                Limit = 5,
            })
            .FirstOrDefault(i => i is Audio a
                && (a.Artists ?? Array.Empty<string>()).Any(x => artists.Contains(x, StringComparer.OrdinalIgnoreCase)));
    }

    private static T? Arg<T>(ActionExecutingContext ctx, string name) where T : struct =>
        ctx.ActionArguments.TryGetValue(name, out var v) && v is T t ? t : null;

    private sealed class RadioResponse
    {
        public List<RadioTrack>? Tracks { get; set; }
    }

    private sealed class RadioTrack
    {
        public string? VideoId { get; set; }
        public string? Title { get; set; }
        public string? Artist { get; set; }
        public string? Album { get; set; }
        public int? DurationSeconds { get; set; }
        public string? Thumbnail { get; set; }
    }
}
