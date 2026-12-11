#!/usr/bin/perl

# ytv_bridge.pl -- JSON line protocol bridge between the GTK4 frontend and the
# existing WWW::YoutubeViewer backend.
#
# The frontend never talks to YouTube directly. It sends one JSON object per
# line on stdin and reads one JSON object per line from stdout:
#
#   --> {"id":1,"method":"search","args":{"keywords":"cats"}}
#   <-- {"id":1,"ok":true,"result":{...}}
#   <-- {"id":1,"ok":false,"error":"..."}
#
# Every request blocks *this* process, never the GUI: the frontend keeps the
# pipe non-blocking and simply waits for the reply, so the window stays live
# while YouTube is being talked to.
#
# Diagnostics go to stderr so that stdout stays a clean protocol channel.

use utf8;
use 5.016;

use warnings;
use FindBin           qw($RealBin);
use File::Spec::Functions qw(catdir catfile curdir);
use Getopt::Long      qw(GetOptions);

my $LIB_DIR  = catdir($RealBin, '..', '..', 'lib');
my $VERBOSE  = 0;
my $APP_NAME = 'GTK YouTube Viewer';

GetOptions(
           'lib=s'     => \$LIB_DIR,
           'verbose'   => \$VERBOSE,
          )
  or die "usage: $0 [--lib DIR] [--verbose]\n";

unshift @INC, $LIB_DIR;

require WWW::YoutubeViewer;
require WWW::YoutubeViewer::Utils;

if (not defined($WWW::YoutubeViewer::VERSION) or $WWW::YoutubeViewer::VERSION lt '3.11') {
    die "need WWW::YoutubeViewer >= 3.11 (found " . ($WWW::YoutubeViewer::VERSION // 'none') . ")\n";
}

# ---------------------------------------------------------------------------
# API error reporting.
#
# The backend treats a failed HTTP response (429 quota, 403, 5xx) as a
# warning and hands back empty results, which the UI cannot tell apart
# from "no videos found". Record the last failed response so handlers can
# turn a dead API call into a real error.
# ---------------------------------------------------------------------------

my $LAST_API_ERROR;

{
    no warnings 'redefine';
    my $orig = \&WWW::YoutubeViewer::_warn_response_error;
    *WWW::YoutubeViewer::_warn_response_error = sub {
        my ($resp, $url) = @_;
        $LAST_API_ERROR = $resp->status_line;
        $orig->($resp, $url);
    };
}

# ---------------------------------------------------------------------------
# Pagination.
#
# The backend synthesizes search-style page tokens from page numbers
# (set_page / page_token), but the frontend pages with the real
# nextPageToken strings the API handed back. Feed those through by
# overriding the token generator for the duration of one request.
# ---------------------------------------------------------------------------

my $PAGE_TOKEN_OVERRIDE;

{
    no warnings 'redefine';
    my $orig = \&WWW::YoutubeViewer::page_token;
    *WWW::YoutubeViewer::page_token = sub {
        my ($self, $number) = @_;
        return $PAGE_TOKEN_OVERRIDE if defined($PAGE_TOKEN_OVERRIDE) and not defined $number;
        return $orig->($self, $number);
    };
}

# Die unless $out has cards or the API call actually succeeded.
sub api_error_check {
    my ($out) = @_;
    return if ref($out) eq 'HASH' and @{ $out->{items} // [] };
    return if not defined $LAST_API_ERROR;

    my $status = $LAST_API_ERROR;
    if ($status =~ /\A429/) {
        die "YouTube's daily quota for the shared API key is exhausted. Try again later.\n";
    }
    die "YouTube API error: $status\n";
}

# ---------------------------------------------------------------------------
# Paths -- mirrors gtk-youtube-viewer so both frontends share one config.
# ---------------------------------------------------------------------------

my $home_dir = $ENV{HOME} || curdir();
my $xdg_config_home = $ENV{XDG_CONFIG_HOME} || catdir($home_dir, '.config');

my $config_dir = $ENV{YTV_CONFIG_DIR} || catdir($xdg_config_home, 'youtube-viewer');
my $local_playlists_dir = catdir($config_dir, 'playlists');
my $config_file         = catfile($config_dir, 'gtk-youtube-viewer.conf');
my $authentication_file = catfile($config_dir, 'reg.dat');
my $api_file            = catfile($config_dir, 'api.json');
my $default_api_file    = '/etc/youtube-viewer/api.json';
my $watch_history_file  = catfile($local_playlists_dir, 'watched_videos.txt');
my $saved_videos_file   = catfile($local_playlists_dir, 'saved_videos.txt');
my $youtube_users_file  = catfile($config_dir, 'youtube_users.txt');

# Subscription caches, shared with the original app (same paths, same format).
my $local_subscription_videos_file = catfile($local_playlists_dir, 'local_subscription_videos.txt');
my $local_subscriptions_data_file  = catfile($config_dir, 'subscriptions.dat');

foreach my $dir ($config_dir, $local_playlists_dir) {
    if (not -d $dir) {
        require File::Path;
        eval { File::Path::make_path($dir) };
    }
}

# ---------------------------------------------------------------------------
# Configuration
#
# The config file is a Perl source file containing `our $CONFIG = {...}`, so
# reading and writing it here keeps the format byte-compatible with the
# original frontend: comments, ordering and Perl literals all survive.
# ---------------------------------------------------------------------------

my %CONFIG;

sub load_config {
    %CONFIG = ();

    if (-e $config_file and -s _) {
        my $loaded = do $config_file;
        if (not defined $loaded and $@) {
            warn "[config] failed to load $config_file: $@\n";
        }
        elsif (ref $main::CONFIG eq 'HASH') {
            %CONFIG = %{$main::CONFIG};
        }
    }

    return \%CONFIG;
}

# Everything before `our $CONFIG` is the human-written header; we keep it
# verbatim so hand-written notes at the top of the file are never lost.
sub config_header {
    return '' if not -e $config_file;
    open my $fh, '<', $config_file or return '';
    local $/;
    my $text = <$fh>;
    close $fh;
    if ($text =~ /^(.*?)our\s+\$CONFIG\s*=/s) {
        return $1;
    }
    return '';
}

sub save_config {
    require Data::Dump;

    my $header = config_header();
    $header = "#!$^X\n\n# $APP_NAME - configuration file\n\nuse utf8;\n\n"
      if $header eq '';

    my $dump = Data::Dump::pp(\%CONFIG);
    $dump =~ s/\Q$home_dir\E/\$ENV{HOME}/g if $home_dir ne '';

    open my $fh, '>', $config_file
      or die "can't write $config_file: $!\n";
    print {$fh} $header, "our \$CONFIG = $dump;\n";
    close $fh;

    return 1;
}

load_config();

# The original lets the config redirect these files; honour the same keys so
# both frontends keep sharing one set of lists no matter what the conf says.
sub sync_file_paths {
    $watch_history_file = $CONFIG{watch_history_file} || $watch_history_file;
    $saved_videos_file  = $CONFIG{saved_videos_file}  || $saved_videos_file;
    $youtube_users_file = $CONFIG{youtube_users_file} || $youtube_users_file;
}

sync_file_paths();

# ---------------------------------------------------------------------------
# Backend objects
# ---------------------------------------------------------------------------

# One backend object per caller: LWP handles are not shareable, so the
# parallel subscription refresh builds a private instance per worker thread.
sub make_yv {
    my $yv = WWW::YoutubeViewer->new(
                                     escape_utf8         => 1,
                                     config_dir          => $config_dir,
                                     hl                  => $CONFIG{hl},
                                     env_proxy           => $CONFIG{env_proxy},
                                     cache_dir           => $CONFIG{cache_dir},
                                     cookie_file         => $CONFIG{cookie_file},
                                     user_agent          => $CONFIG{user_agent},
                                     http_proxy          => $CONFIG{http_proxy},
                                     timeout             => $CONFIG{timeout} // 30,
                                     authentication_file => $authentication_file,
                                   );
    $yv->load_credentials($default_api_file) if -f $default_api_file;
    $yv->load_credentials($api_file)         if -f $api_file;
    $yv->load_authentication_tokens();
    return $yv;
}

my $yv_obj = make_yv();

my $yv_utils = WWW::YoutubeViewer::Utils->new(
    thousand_separator   => $CONFIG{thousand_separator} // ',',
    youtube_url_format   => $CONFIG{youtube_video_url},
);

# Push the config values the backend reads off its own accessors.
sub apply_backend_options {
    foreach my $option (qw(
                            maxResults order safeSearch regionCode hl
                            videoCaption videoCategoryId videoDefinition
                            videoDimension videoDuration videoEmbeddable
                            videoLicense videoSyndicated publishedAfter
                            publishedBefore debug http_proxy user_agent
                            timeout prefer_mp4 prefer_av1 force_fallback
                            bypass_age_gate_native bypass_age_gate_with_proxy
                            comments_order
                          )) {
        next if not defined $CONFIG{$option};
        my $setter = 'set_' . $option;
        eval { $yv_obj->$setter($CONFIG{$option}) };
    }
    return 1;
}

apply_backend_options();

# ---------------------------------------------------------------------------
# Normalization -- flatten the API's deeply nested items into the flat cards
# the frontend renders.
# ---------------------------------------------------------------------------

sub _num {
    my ($n) = @_;
    return '' if not defined $n;
    return $yv_utils->short_human_number($n) if $n =~ /\A\d+\z/ and $n >= 1000;
    return $n;
}

sub card_from_entry {
    my ($entry) = @_;
    return undef if ref $entry ne 'HASH';

    my %card = (raw => undef);

    my $kind;
    if ($yv_utils->is_video($entry)) {
        $kind = 'video';
    }
    elsif ($yv_utils->is_playlist($entry)) {
        $kind = 'playlist';
    }
    elsif ($yv_utils->is_channel($entry) || $yv_utils->is_subscription($entry)) {
        $kind = 'channel';
    }
    else {
        return undef;
    }

    my $id = do {
        if    ($kind eq 'video')    { $yv_utils->get_video_id($entry) }
        elsif ($kind eq 'playlist') { $yv_utils->get_playlist_id($entry) }
        else                        { $yv_utils->get_channel_id($entry) }
    };

    return undef if not defined($id) or ref $id;

    my $views = eval { $yv_utils->get_views_approx($entry) } // eval { $yv_utils->get_views($entry) };

    %card = (
        kind       => $kind,
        id         => $id,
        title      => ($yv_utils->get_title($entry)       // ''),
        channel    => ($yv_utils->get_channel_title($entry) // ''),
        channel_id => ($yv_utils->get_channel_id($entry)  // ''),
        thumbnail  => ($yv_utils->get_thumbnail_url($entry, $CONFIG{thumbnail_type} // 'medium') // ''),
        duration   => ($yv_utils->get_time($entry)        // ''),
        published  => ($yv_utils->get_publication_age_approx($entry) // ''),
        views      => _num($views),
        description => ($yv_utils->get_description($entry) // ''),
    );

    if ($kind eq 'playlist') {
        $card{count} = ($yv_utils->get_playlist_item_count($entry) // '');
    }
    elsif ($kind eq 'channel') {
        $card{subs}    = _num(eval { $yv_utils->get_channel_subscriber_count($entry) });
        $card{videos}  = _num(eval { $yv_utils->get_channel_video_count($entry) });
    }

    return \%card;
}

# Read the local subscription list (youtube_users.txt), exactly as the
# original app's read_channels_from_file does: "CHANNEL_ID Name" per line,
# comments and malformed lines skipped, deduped by ID, sorted by name.
sub subs_read_channels {
    return () if not -f $youtube_users_file;

    open my $fh, '<:utf8', $youtube_users_file or return ();
    my (@out, %seen);
    while (my $line = <$fh>) {
        $line =~ s/\s+\z//;
        next if $line =~ /\A#/ or $line !~ /\S\s+\S/;
        my ($id, $name) = split(/ /, $line, 2);
        next if $seen{$id}++;
        push @out, [$id, $name];
    }
    close $fh;

    return sort { fc($a->[1]) cmp fc($b->[1]) } @out;
}

# Fetch uploads for many channels at once. A 230-channel subscription list
# means 230 playlistItems calls; sequentially that is a multi-minute first
# refresh. A small worker pool -- each worker with its own backend object,
# since LWP handles are not shareable -- cuts it to seconds. Falls back to
# the sequential path when threads are unavailable.
# Thread::Queue hands back *shared* references. They behave like plain data
# until something inspects them too closely (Storable serializes the sharing
# magic, and a retrieved shared ref dies on `exists`), so every payload that
# leaves the pool is round-tripped through JSON back to plain Perl. The
# payloads are JSON-native anyway.
sub plain_data {
    require JSON::PP;
    state $jp = JSON::PP->new;
    return $jp->decode($jp->encode($_[0]));
}

sub fetch_uploads_parallel {
    my ($infos, $per_channel) = @_;

    my $have_threads = eval { require threads; require Thread::Queue; 1 };
    if (not $have_threads or @$infos <= 3) {
        my %out;
        local $yv_obj->{maxResults} = $per_channel;
        for my $info (@$infos) {
            my $uploads = eval { $yv_obj->uploads($info->{id}) };
            $out{ $info->{id} } =
              $yv_utils->has_entries($uploads) ? [ @{ $uploads->{results}{items} // [] } ] : [];
        }
        return %out;
    }

    my $workers = @$infos < 8 ? scalar(@$infos) : 8;
    my $jobs = Thread::Queue->new(map { $_->{id} } @$infos);
    $jobs->end;
    my $done = Thread::Queue->new;

    my @pool = map {
        threads->create(
            sub {
                my $yv = make_yv();
                $yv->{maxResults} = $per_channel;
                while (defined(my $id = $jobs->dequeue)) {
                    my $uploads = eval { $yv->uploads($id) };
                    my $items   = (($uploads // {})->{results}{items} // []);
                    $done->enqueue([ $id, ref($items) eq 'ARRAY' ? $items : [] ]);
                }
            })
    } 1 .. $workers;
    $_->join for @pool;

    my %out;
    while (defined(my $r = $done->dequeue_nb)) { $out{ $r->[0] } = plain_data($r->[1]) }
    return %out;
}

# Slice one page out of the merged feed's video IDs. The full list can hold
# thousands of IDs (230 channels x 20 uploads each); resolving them all
# through videos.list would take minutes, so only the requested window of
# IDs gets card details. page_token is the plain offset of the next window.
sub subs_page {
    my ($args, $ids, $channels, %extra) = @_;

    my $limit = int($args->{limit} // 60) || 60;
    my $offset = $args->{page_token} // 0;
    $offset = 0 if "$offset" !~ /\A\d+\z/;
    $offset += 0;

    my $last = $#$ids;
    return { items => [], channels => $channels, total => 0, %extra } if $last < 0 or $offset > $last;

    my $end = $offset + $limit - 1;
    $end = $last if $end > $last;

    my @window = @{$ids}[ $offset .. $end ];
    my $next   = $end < $last ? '' . ($end + 1) : undef;

    return {
        items    => resolve_video_cards(@window),
        next     => $next,
        channels => $channels,
        total    => scalar(@$ids),
        %extra,
    };
}

# Resolve video IDs to cards through videos.list, 50 at a time (the API's
# batch limit). Keeps the caller's order, which videos.list preserves.
sub resolve_video_cards {
    my (@ids) = @_;

    my @cards;
    while (@ids) {
        my @batch = splice(@ids, 0, 50);
        my $details = eval {
            $yv_obj->video_details(join(',', @batch), 'contentDetails,statistics,snippet');
        };
        next if not defined $details;

        foreach my $item (@{ $details->{results}{items} // [] }) {
            my $card = card_from_entry($item) or next;
            push @cards, $card;
        }
    }
    return \@cards;
}

# Streaming URLs with one yt-dlp run instead of upstream's two.
#
# WWW::YoutubeViewer::get_streaming_urls always re-extracts through yt-dlp
# (its guard starts with a literal `1 or ...`) and discards the URLs it
# already had, then spawns yt-dlp a second time for captions when the first
# pass found none. Worse, both runs use `--all-formats
# --dump-single-json`, measured here at 17s apiece -- so every play sat on
# the loading chip for 10-35s. The Innertube URLs it discards cannot be
# used as a shortcut either: they are client-bound and googlevideo
# answers mpv with a 403 (verified for the ANDROID and IOS clients here).
#
# One plain `--dump-single-json` run (about 6s for the same videos)
# provides both the playable URLs and the caption tracks, converted the
# same way upstream converts them. Anything it cannot handle falls
# through to the full upstream routine and its fallbacks.
sub streaming_urls_fast {
    my ($video_id) = @_;

    if ($yv_obj->get_ytdl and $yv_obj->_ytdl_is_available) {

        my @ytdl_cmd = ($yv_obj->get_ytdl_cmd(), '--dump-single-json', '--no-playlist');

        my $cookie_file = $yv_obj->get_cookie_file;
        if (defined($cookie_file) and -f $cookie_file) {
            push @ytdl_cmd, '--cookies', quotemeta($cookie_file);
        }

        my $json = $yv_obj->proxy_stdout(@ytdl_cmd, quotemeta("https://www.youtube.com/watch?v=" . $video_id));
        my $ref  = $yv_obj->parse_json_string($json // '');

        if (ref($ref) eq 'HASH' and ref($ref->{formats}) eq 'ARRAY' and @{$ref->{formats}}) {

            # Same conversion as WWW::YoutubeViewer::_extract_from_ytdl.
            my @urls;
            foreach my $format (@{$ref->{formats}}) {
                next if not exists($format->{format_id}) or not exists($format->{url});

                my $id = $format->{format_id};
                if ($id =~ /(^[0-9]+)-[0-9]/) {
                    $id = $1;
                    ($format->{format_note} // '') =~ /\boriginal\b/i or next;
                }

                push @urls,
                  {
                    itag => $id,
                    url  => $format->{url},
                    type => ((($format->{format} // '') =~ /audio only/i) ? 'audio/' : 'video/') . $format->{ext},
                  };
            }

            if (@urls) {

                # Same caption derivation as _fallback_extract_captions,
                # from the JSON already in hand instead of a second spawn.
                my @captions;
                my $has_subtitles = 0;
                foreach my $key (qw(subtitles automatic_captions)) {
                    my $ccaps = $ref->{$key} // next;
                    ref($ccaps) eq 'HASH' or next;

                    foreach my $lang_code (sort keys %$ccaps) {
                        my ($caption_info) = grep { ($_->{ext} // '') eq 'srv1' } @{$ccaps->{$lang_code}};
                        if (defined($caption_info) and ref($caption_info) eq 'HASH' and defined($caption_info->{url})) {
                            push @captions,
                              {
                                kind         => ($key eq 'automatic_captions' ? 'asr' : ''),
                                languageCode => $lang_code,
                                baseUrl      => $caption_info->{url},
                              };
                            $has_subtitles = 1 if $key eq 'subtitles';
                        }
                    }
                    last if $has_subtitles;
                }
                push @captions, $yv_obj->_make_translated_captions(\@captions) if $has_subtitles;

                # Caption parity with the old flow: GetCaption exact-matches
                # language codes, and the player response's own tracks are
                # the ones it was written against (yt-dlp's may only carry
                # regional codes like en-GB plus tlang copies whose timedtext
                # requests fail). One Innertube call buys them back; the
                # yt-dlp-derived list remains as fallback.
                my %info   = $yv_obj->_get_video_info($video_id);
                my $player = defined($info{player_response}) ? $yv_obj->parse_json_string($info{player_response}) : {};
                my $tracks = $player->{captions}{playerCaptionsTracklistRenderer}{captionTracks};
                if (ref($tracks) eq 'ARRAY' and @$tracks) {
                    my @human = grep { ($_->{kind} // '') ne 'asr' } @$tracks;
                    my @from_player = (@human, @$tracks);
                    foreach my $caption (@from_player) {
                        $caption->{baseUrl} =~ s{\bfmt=srv[0-9]\b}{fmt=srv1}g
                          if defined($caption->{baseUrl});
                    }
                    push @from_player, $yv_obj->_make_translated_captions(\@from_player);
                    @captions = @from_player if @from_player;
                }

                return (\@urls, \@captions, { title => ($ref->{title} // '') });
            }
        }
    }

    return $yv_obj->get_streaming_urls($video_id);
}

sub comment_from_entry {
    my ($entry) = @_;
    return undef if ref $entry ne 'HASH';

    my $s = $entry->{snippet} // {};
    return {
        id        => ($entry->{id}       // ''),
        author    => ($s->{authorDisplayName} // 'Unknown'),
        avatar    => ($s->{authorProfileImageUrl} // ''),
        text      => ($s->{textPlain} // $s->{textDisplay} // ''),
        likes     => int($s->{likeCount} // 0),
        published => ($s->{publishedAt} // ''),
    };
}

sub cards_from_results {
    my ($results) = @_;

    my $info  = ref($results) eq 'HASH' ? ($results->{results} // {}) : {};
    my $items = $info->{items} // [];

    my @cards;
    foreach my $item (@$items) {
        my $card = card_from_entry($item) or next;
        next if $card->{id} eq '';
        push @cards, $card;
    }

    return {
        items     => \@cards,
        next      => $info->{nextPageToken},
        prev      => $info->{prevPageToken},
    };
}

# Enrich a batch of cards with statistics the search endpoint omits.
sub enrich_cards {
    my ($cards) = @_;

    my @video_ids;
    foreach my $card (@$cards) {
        push @video_ids, $card->{id} if $card->{kind} eq 'video';
    }
    return if not @video_ids;

    my @batch = splice(@video_ids, 0, 50);
    return if not @batch;

    my $details = eval {
        $yv_obj->video_details(join(',', @batch), 'contentDetails,statistics,snippet');
    };
    return if not defined $details;

    my $items = $details->{results}{items} // [];
    my %by_id = map { ($_->{id} // '') => $_ } @$items;

    foreach my $card (@$cards) {
        my $extra = $by_id{$card->{id}} or next;

        my $duration = $yv_utils->get_time($extra);
        $card->{duration} = $duration if defined($duration) and $duration ne '';

        my $views = eval { $yv_utils->get_views_approx($extra) };
        $card->{views} = $views if defined($views) and $views ne '';

        my $age = $yv_utils->get_publication_age_approx($extra);
        $card->{published} = $age if defined($age) and $age ne '';

        my $desc = $yv_utils->get_description($extra);
        $card->{description} = $desc if defined($desc) and length $desc;
    }

    return 1;
}

# ---------------------------------------------------------------------------
# Methods
# ---------------------------------------------------------------------------

# Map a list name to its file: the two special lists or a local playlist,
# addressed by file name or by display name.
sub resolve_list_file {
    my ($name) = @_;
    $name //= '';

    return $watch_history_file if $name eq 'history';
    return $saved_videos_file  if $name eq 'saved';

    (my $base = $name) =~ s{.*/}{};
    my $file = catfile($local_playlists_dir, $base);
    return $file if -f $file;

    $file = catfile($local_playlists_dir, "$base.txt");
    return $file if -f $file;

    # Fall back to a display-name match ("My List" for "My List -- PLxx.txt").
    for my $path (grep { -f $_ } glob(catfile($local_playlists_dir, '*.txt'))) {
        my $basename = (split m{/}, $path)[-1];
        return $path if playlist_display_name($basename) eq $name;
    }

    die "Unknown list: $name\n";
}

# "Mix -- PLabc.txt" / "My_List.txt" -> "Mix" / "My List".
sub playlist_display_name {
    my ($basename) = @_;
    (my $title = $basename) =~ s/\.txt\z//;
    $title =~ s/ -- (?:PL|UU|RD)[-\w]+\z//;
    $title =~ s/_/ /g;
    return $title;
}

my %METHODS = (

    ping => sub {
        return {
            ok        => 1,
            version   => $WWW::YoutubeViewer::VERSION,
            logged_in => (defined $yv_obj->get_access_token() ? \1 : \0),
        };
    },

    # ---- configuration ---------------------------------------------------

    'config.get' => sub {
        load_config();
        sync_file_paths();
        my %out = map { ($_ => $CONFIG{$_}) } grep { not /^active_/ } keys %CONFIG;
        return {
            config => \%out,
            file   => $config_file,
        };
    },

    'config.set' => sub {
        my ($args) = @_;
        my $patch = $args->{config} // {};
        die "config must be an object\n" if ref $patch ne 'HASH';

        # JSON booleans arrive as blessed references; the config uses 0/1.
        foreach my $key (keys %$patch) {
            my $value = $patch->{$key};
            if (ref($value) eq 'SCALAR' or ref($value) =~ /\AJSON::PP::(?:true|false)\z/) {
                $value = $$value ? 1 : 0;
            }
            $CONFIG{$key} = $value;
        }

        sync_file_paths();
        apply_backend_options();
        save_config();

        my %out = map { ($_ => $CONFIG{$_}) } grep { not /^active_/ } keys %CONFIG;
        return { config => \%out };
    },

    'config.reset' => sub {
        my ($args) = @_;
        my $keys = $args->{keys} // [];
        delete $CONFIG{$_} for @$keys;
        apply_backend_options();
        save_config();
        return { ok => \1 };
    },

    # ---- API credentials ---------------------------------------------------
    # api.json holds the YouTube Data API key (and optional OAuth pair).
    # It is a separate file from the conf, shared with the original frontend.
    # Writing it rebuilds the backend object so a new key takes effect
    # without restarting the app.

    'api.get' => sub {
        require JSON::PP;
        my %creds;
        if (-f $api_file) {
            open my $fh, '<', $api_file or die "api.json: $!\n";
            my $raw = do { local $/; <$fh> };
            close $fh;
            my $parsed = eval { JSON::PP->new->utf8->decode($raw) };
            %creds = %{ $parsed // {} } if ref $parsed eq 'HASH';
        }
        return {
            file          => $api_file,
            key           => $creds{key}           // '',
            client_id     => $creds{client_id}     // '',
            client_secret => $creds{client_secret} // '',
        };
    },

    'api.set' => sub {
        my ($args) = @_;
        require JSON::PP;

        my %creds;
        for my $field (qw(key client_id client_secret)) {
            my $value = $args->{$field} // '';
            $value =~ s/\A\s+|\s+\z//g;
            $creds{$field} = $value;
        }

        # Write atomically and keep the file private: it holds a secret.
        my $tmp = "$api_file.tmp";
        open my $fh, '>', $tmp or die "api.json: $!\n";
        print {$fh} JSON::PP->new->canonical->utf8->encode(\%creds);
        close $fh or die "api.json: $!\n";
        chmod 0600, $tmp;
        rename $tmp, $api_file or die "api.json: $!\n";

        $yv_obj = make_yv();    # pick up the new key right away
        return { file => $api_file, key_set => ($creds{key} ne '') ? \1 : \0 };
    },

    # ---- browsing --------------------------------------------------------

    search => sub {
        my ($args) = @_;

        my $keywords = $args->{keywords} // '';
        die "no keywords\n" if $keywords =~ /\A\s*\z/;

        my @types = @{ $args->{types} // ['video'] };
        my $type  = join(',', @types) || 'video';

        apply_backend_options();

        $yv_obj->set_order($args->{order})           if defined $args->{order};
        $yv_obj->set_safeSearch($args->{safe_search}) if defined $args->{safe_search};
        $yv_obj->set_videoDuration($args->{duration}) if defined $args->{duration};
        $yv_obj->set_videoDefinition($args->{definition}) if defined $args->{definition};
        $yv_obj->set_videoCaption($args->{caption})  if defined $args->{caption};
        $yv_obj->set_videoLicense($args->{license})  if defined $args->{license};
        $yv_obj->set_videoCategoryId($args->{category_id}) if defined $args->{category_id};
        $yv_obj->set_maxResults($args->{max_results}) if defined $args->{max_results};
        $yv_obj->set_channelId($args->{channel_id})  if defined $args->{channel_id};

        # publishedAfter/Before are dates: the backend passes them straight
        # to the API, which wants ISO 8601.
        $yv_obj->set_publishedAfter($args->{published_after}) if defined $args->{published_after};
        $yv_obj->set_publishedBefore($args->{published_before}) if defined $args->{published_before};

        my $results = $yv_obj->search_for($type, $keywords);
        my $out     = cards_from_results($results);
        api_error_check($out);
        enrich_cards($out->{items});

        return $out;
    },

    trending => sub {
        my ($args) = @_;

        apply_backend_options();
        $yv_obj->set_maxResults($args->{max_results}) if defined $args->{max_results};
        $yv_obj->set_regionCode($args->{region})      if defined $args->{region};

        # videos.list chart=mostPopular is the real trending feed. The
        # backend's popular_videos() runs it through search.list instead,
        # which costs 100x the quota per call and runs dry fast on a key
        # shared by every youtube-viewer user.
        my %url_args = (chart => 'mostPopular', part => 'snippet,statistics');
        $url_args{pageToken} = $args->{page_token} if defined $args->{page_token};

        my $results = $yv_obj->_get_results($yv_obj->_make_videos_url(%url_args));
        my $out     = cards_from_results($results);
        api_error_check($out);
        enrich_cards($out->{items});
        return $out;
    },

    'related.videos' => sub {
        my ($args) = @_;
        my $results = $yv_obj->related_to_videoID($args->{video_id});
        my $out     = cards_from_results($results);
        api_error_check($out);
        enrich_cards($out->{items});
        return $out;
    },

    'videos.details' => sub {
        my ($args) = @_;
        my $ids = $args->{ids} // [];
        return { items => [] } if not @$ids;

        my $details = $yv_obj->video_details(join(',', @$ids), 'contentDetails,statistics,snippet');
        my $items   = $details->{results}{items} // [];

        my @cards;
        foreach my $item (@$items) {
            my $card = card_from_entry($item) or next;
            my $stats = $item->{statistics} // {};
            $card->{likes}          = ($stats->{likeCount}   // 0) + 0;
            $card->{views_exact}    = ($stats->{viewCount}   // 0) + 0;
            $card->{comments_total} = ($stats->{commentCount} // 0) + 0;
            push @cards, $card;
        }
        return { items => \@cards };
    },

    'video.comments' => sub {
        my ($args) = @_;
        my $video_id = $args->{video_id} or die "no video_id\n";

        apply_backend_options();    # carries comments_order (time | relevance)
        my $results = $yv_obj->comments_from_video_id($video_id);
        my $info    = $results->{results} // {};

        my @items;
        foreach my $thread (@{ $info->{items} // [] }) {
            my $snippet = $thread->{snippet} // {};
            my $top     = comment_from_entry($snippet->{topLevelComment});
            next if not $top;

            $top->{reply_count} = int($snippet->{totalReplyCount} // 0);
            $top->{replies}     = [
                grep { defined $_ }
                map { comment_from_entry($_) } @{ ($thread->{replies} // {})->{comments} // [] }
            ];
            push @items, $top;
        }

        my $out = {
            items => \@items,
            next  => $info->{nextPageToken},
            total => int($info->{totalResults} // 0),
        };
        api_error_check($out);
        return $out;
    },

    'channels.info' => sub {
        my ($args) = @_;
        apply_backend_options();

        my $results = $yv_obj->channel_from_id($args->{channel_id}, 'snippet,statistics');
        api_error_check($results);

        # Note the arrow: `(...)[0]` would be a list slice of the arrayref.
        my $item = (($results->{results} // {})->{items} // [])->[0];
        die "Channel not found.\n" if not defined $item;

        my $snippet = $item->{snippet}    // {};
        my $stats   = $item->{statistics} // {};
        my $thumbs  = $snippet->{thumbnails} // {};

        # The API dropped the *CountText fields in 2022; the display strings
        # are built from the raw numbers. Zeroes are omitted (topic channels
        # report videoCount 0 while still having uploads).
        my $phrase = sub {
            my ($count, $noun) = @_;
            return '' if not defined $count or $count == 0;
            return _num($count) . " $noun";
        };

        return {
            id          => $item->{id} // $args->{channel_id},
            title       => $snippet->{title}       // '',
            description => $snippet->{description} // '',
            avatar      => (($thumbs->{medium} // $thumbs->{high} // $thumbs->{default} // {})->{url} // ''),
            country     => $snippet->{country} // '',
            subs        => $phrase->($stats->{subscriberCount}, 'subscribers'),
            subs_exact  => ($stats->{subscriberCount} // 0) + 0,
            videos      => $phrase->($stats->{videoCount}, 'videos'),
            views       => $phrase->($stats->{viewCount}, 'views'),
        };
    },

    'channels.resolve' => sub {
        my ($args) = @_;
        apply_backend_options();

        my $name = $args->{name} // '';
        die "no name\n" if $name eq '';

        if ($name =~ /\A\@/) {
            # @handles: channels.list?forHandle= (no leading @).
            my $results = $yv_obj->_get_results(
                $yv_obj->_make_channels_url(forHandle => substr($name, 1), part => 'snippet')
            );
            api_error_check($results);
            my $item = (($results->{results} // {})->{items} // [])->[0];
            die "Channel not found.\n" if not defined $item;
            return { channel_id => $item->{id} };
        }

        # Legacy /user/ names.
        my $id = $yv_obj->channel_id_from_username($name);
        die "Channel not found.\n" if not defined $id;
        return { channel_id => $id };
    },

    'playlists.info' => sub {
        my ($args) = @_;
        apply_backend_options();

        my $results = $yv_obj->playlist_from_id($args->{playlist_id}, 'snippet,contentDetails');
        api_error_check($results);

        # Note the arrow: `(...)[0]` would be a list slice of the arrayref.
        my $item = (($results->{results} // {})->{items} // [])->[0];
        die "Playlist not found.\n" if not defined $item;

        my $snippet = $item->{snippet} // {};
        my $thumbs  = $snippet->{thumbnails} // {};

        return {
            id          => $item->{id} // $args->{playlist_id},
            title       => $snippet->{title}       // '',
            description => $snippet->{description} // '',
            author      => $snippet->{channelTitle} // '',
            author_id   => $snippet->{channelId}    // '',
            count       => ($item->{contentDetails}{itemCount} // 0) + 0,
            thumbnail   => (($thumbs->{high} // $thumbs->{medium} // $thumbs->{default} // {})->{url} // ''),
        };
    },

    'playlists.videos' => sub {
        my ($args) = @_;
        apply_backend_options();

        # The dispatcher already set $PAGE_TOKEN_OVERRIDE from args.
        my $results = $yv_obj->videos_from_playlist_id($args->{playlist_id});
        my $out     = cards_from_results($results);
        api_error_check($out);
        enrich_cards($out->{items});
        return $out;
    },

    'channels.videos' => sub {
        my ($args) = @_;
        apply_backend_options();

        my $results = $yv_obj->uploads($args->{channel_id});
        my $out     = cards_from_results($results);
        api_error_check($out);
        enrich_cards($out->{items});
        return $out;
    },

    'channels.popular' => sub {
        my ($args) = @_;
        apply_backend_options();
        $yv_obj->set_maxResults($args->{max_results}) if defined $args->{max_results};

        # search.list ordered by viewCount within the channel: the same
        # "Popular" tab the website shows (and the original app's menu).
        my $results = $yv_obj->popular_videos($args->{channel_id});
        my $out     = cards_from_results($results);
        api_error_check($out);
        enrich_cards($out->{items});
        return $out;
    },

    'channels.playlists' => sub {
        my ($args) = @_;
        apply_backend_options();

        my $results = $yv_obj->playlists($args->{channel_id});
        my $out     = cards_from_results($results);
        api_error_check($out);
        return $out;
    },

    'channels.favorites' => sub {
        my ($args) = @_;
        apply_backend_options();

        # A channel's favorites playlist is frequently private or absent;
        # that reads as an empty list, not as an API failure. Only quota
        # exhaustion is worth surfacing here.
        $LAST_API_ERROR = undef;
        my $results = $yv_obj->favorites($args->{channel_id});
        my $out     = cards_from_results($results);
        api_error_check($out) if ($LAST_API_ERROR // '') =~ /\A429/;
        enrich_cards($out->{items});
        return $out;
    },

    # ---- local subscriptions ---------------------------------------------
    #
    # The original app's subscriptions are local: youtube_users.txt holds
    # "CHANNEL_ID Name" lines, subscriptions.dat caches each channel's
    # recent uploads (keyed by video count, so only channels that posted
    # new videos are re-fetched), and local_subscription_videos.txt holds
    # the merged video IDs. Same files, same rules, so both apps share one
    # subscription state.

    'subs.list' => sub {
        my @items = map { { id => $_->[0], name => $_->[1] } } subs_read_channels();
        return { items => \@items };
    },

    'subs.add' => sub {
        my ($args) = @_;

        my $channel_id = $args->{channel_id} // '';
        die "Invalid channel ID.\n" if $channel_id !~ /\AUC[\w-]{22}\z/;

        my $name = $args->{name} // '';
        $name =~ s/\s+/ /g, $name =~ s/\A | \z//g;

        if ($name eq '') {
            # Look the title up so the file stays useful for the original app.
            my $results = eval { $yv_obj->channel_from_id($channel_id, 'snippet') };
            $name = ((($results // {})->{results}{items} // [])->[0] // {})->{snippet}{title}
              // "channel $channel_id";
        }

        my (@lines, $found);
        if (open my $fh, '<:utf8', $youtube_users_file) {
            @lines = grep { /\S/ } <$fh>;
            close $fh;
        }

        my $entry = "$channel_id $name\n";
        @lines = map {
            my ($id) = split(/ /, $_, 2);
            (defined $id and $id eq $channel_id) ? do { $found++; $entry } : $_
        } @lines;
        push @lines, $entry if not $found;

        open my $fh, '>:utf8', $youtube_users_file or die "can't write $youtube_users_file: $!\n";
        print {$fh} @lines;
        close $fh;

        return { id => $channel_id, name => $name, added => ($found ? '' : 1) };
    },

    'subs.remove' => sub {
        my ($args) = @_;

        my $channel_id = $args->{channel_id} // '';
        return { removed => '' } if not -f $youtube_users_file;

        open my $fh, '<:utf8', $youtube_users_file or die "can't read $youtube_users_file: $!\n";
        my @lines = <$fh>;
        close $fh;

        my $before = @lines;
        @lines = grep {
            my ($id) = split(/ /, $_, 2);
            not(defined $id and $id eq $channel_id);
        } @lines;

        if (@lines != $before) {
            open my $fh, '>:utf8', $youtube_users_file or die "can't write $youtube_users_file: $!\n";
            print {$fh} @lines;
            close $fh;
        }
        return { removed => (@lines != $before ? 1 : '') };
    },

    # The merged subscription feed: newest video first, from every channel
    # in youtube_users.txt. Mirrors the original app's incremental cache:
    # channels whose video count is unchanged since subscriptions.dat keep
    # their cached uploads, so a refresh only re-fetches active channels.
    'subs.feed' => sub {
        my ($args) = @_;
        state $t0 = time;
        state $d0 = $t0;

        my @channels = subs_read_channels();
        return { items => [], channels => 0 } if not @channels;

        # Same 10-minute cache rule as the original app: while the ID file
        # is fresh and newer than the subscription list, serve it as-is.
        # `force` bypasses it outright: the frontend asks for that after the
        # subscription list changed under us (a browser import merges into
        # youtube_users.txt outside this process), where the mtime rule can
        # be fooled by a rebuild that started before the merge but wrote the
        # ID file after it -- leaving a cache file newer than the list it
        # no longer matches, served until the app restarts.
        if (   not $args->{force}
            and $t0 != $d0
            and (time - $t0 <= 600)
            and (-f $local_subscription_videos_file)
            and (-M $local_subscription_videos_file) < (-M $youtube_users_file)) {
            $t0 = time + 1;

            open my $fh, '<', $local_subscription_videos_file or return { items => [] };
            my @ids = grep { /\S/ } map { s/\A\s+|\s+\z//gr } <$fh>;
            close $fh;

            return subs_page($args, \@ids, scalar(@channels), cached => 1);
        }
        $t0 = time + 1;
        $LAST_API_ERROR = undef;  # only errors from this build count below

        my $per_channel = $CONFIG{subscription_videos_per_channel} || 10;

        my @items;
        my @ids = map { $_->[0] } @channels;
        while (@ids) {
            my $results = $yv_obj->channel_from_id(join(',', splice(@ids, 0, 50)), 'statistics,id');
            my $items   = (($results // {})->{results}{items} // []);
            push @items, @$items if ref($items) eq 'ARRAY';
        }

        if (not @items) {
            # A dead API would otherwise wipe the cache files with nothing.
            api_error_check({ items => [] });
            die "No channel data for the subscription list.\n";
        }

        require Storable;

        my $prev = { channel_data => {} };
        if (-f $local_subscriptions_data_file and not -z _) {
            my $loaded = eval { Storable::retrieve($local_subscriptions_data_file) };
            $prev = $loaded if ref($loaded) eq 'HASH' and ref($loaded->{channel_data}) eq 'HASH';
        }

        my @need;
        foreach my $info (@items) {
            my $prev_info = $prev->{channel_data}{ $info->{id} };

            if (   not defined($prev_info)
                or not exists($prev_info->{videos})
                or ($yv_utils->get_channel_video_count($info) // 0)
                != ($yv_utils->get_channel_video_count($prev_info) // 0)) {
                push @need, $info;
            }
            else {
                $info->{videos} = $prev_info->{videos};
            }
        }

        if (@need) {
            my %fetched = fetch_uploads_parallel(\@need, $per_channel);
            foreach my $info (@need) {
                my $items = $fetched{ $info->{id} } // [];
                next if not @$items;
                push @{ $info->{videos} }, @$items;
                my %seen;
                @{ $info->{videos} } =
                  grep { !$seen{ $yv_utils->get_video_id($_) // '' }++ } @{ $info->{videos} };
            }
        }

        Storable::store({ channel_data => { map { $_->{id} => $_ } @items } },
                        $local_subscriptions_data_file)
          if @items;

        my @videos = sort { $yv_utils->compare_published_dates($b, $a) }
          map  { @{$_->{videos}} } grep { ref($_->{videos}) eq 'ARRAY' } @items;

        my @video_ids = grep { defined && length } map { $yv_utils->get_video_id($_) } @videos;

        if (not @video_ids) {
            # Every channel looked fine but no uploads arrived: almost
            # always a dead API mid-build, not a genuinely quiet feed.
            api_error_check({ items => [] });
        }

        if (open my $fh, '>', $local_subscription_videos_file) {
            say {$fh} join("\n", @video_ids);
            close $fh;
        }

        return subs_page($args, \@video_ids, scalar(@items));
    },

    subscriptions => sub {
        my ($args) = @_;
        apply_backend_options();

        my $results = $yv_obj->subscriptions;
        my $out     = cards_from_results($results);
        api_error_check($out);
        return $out;
    },

    'subscriptions.videos' => sub {
        my ($args) = @_;
        apply_backend_options();

        my $results = $yv_obj->subscription_videos;
        my $out     = cards_from_results($results);
        api_error_check($out);
        enrich_cards($out->{items});
        return $out;
    },

    # ---- playback --------------------------------------------------------

    'video.stream_url' => sub {
        my ($args) = @_;
        my $video_id = $args->{video_id} or die "no video_id\n";

        my ($urls, $captions, $info) = streaming_urls_fast($video_id);
        die "no streaming urls for $video_id\n" if not defined $urls;

        require WWW::YoutubeViewer::Itags;
        state $yv_itags = WWW::YoutubeViewer::Itags->new();

        my ($streaming, $resolution) = $yv_itags->find_streaming_url(
            urls                => $urls,
            resolution          => $CONFIG{resolution}          // 'best',
            hfr                 => $CONFIG{hfr}                 // 1,
            ignore_av1          => $CONFIG{ignore_av1}          // 0,
            prefer_m4a          => $CONFIG{prefer_m4a}          // 0,
            prefer_mp4          => $CONFIG{prefer_mp4}          // 0,
            audio_quality       => $CONFIG{audio_quality}       // 'best',
            # A merged (progressive) stream carries its own audio, which is
            # what queue playback needs: one mpv process cannot attach a
            # separate --audio-file to every entry.
            split_videos        => ($args->{merged} ? 0 : $CONFIG{split_videos}   // 1),
            dash_segmented      => ($args->{merged} ? 0 : $CONFIG{dash_segmented}  // 1),
            ignored_projections => $CONFIG{ignored_projections} // [],
        );

        die "no playable stream for $video_id\n" if not defined $streaming;

        # split_videos gives the video and audio in separate streams; mpv
        # takes the audio as a second input.
        my ($video_url, $audio_url);

        for my $stream (ref($streaming) eq 'ARRAY' ? @{$streaming} : ($streaming)) {
            if (ref($stream) eq 'HASH') {
                $video_url //= $stream->{url};
                $audio_url //= (ref($stream->{__AUDIO__}) eq 'HASH' ? $stream->{__AUDIO__}{url} : undef);
            }
            else {
                $video_url //= $stream;
            }
        }

        # Closed captions, like the original: download the SRT for one of the
        # preferred languages (cached in cache_dir) and hand it to the player.
        my $srt_file;
        if (($CONFIG{get_captions} // 1) and ref($captions) eq 'ARRAY' and @$captions) {
            eval {
                require WWW::YoutubeViewer::GetCaption;
                require File::Path;
                my $cache_dir = $CONFIG{cache_dir} // catdir(
                    $ENV{XDG_CACHE_HOME} || catdir($home_dir, '.cache'),
                    'youtube-viewer',
                );
                File::Path::make_path($cache_dir) if not -d $cache_dir;
                my $yv_cap = WWW::YoutubeViewer::GetCaption->new(
                    auto_captions => $CONFIG{auto_captions} // 0,
                    captions_dir  => $cache_dir,
                    captions      => $captions,
                    languages     => $CONFIG{srt_languages} // ['en', 'es'],
                    yv_obj        => $yv_obj,
                );
                $srt_file = $yv_cap->save_caption($video_id);
            };
        }

        return {
            video_url  => $video_url,
            audio_url  => $audio_url,
            resolution => $resolution,
            srt_file   => $srt_file,
            title      => ($info->{title} // ''),
        };
    },

    # ---- local state -----------------------------------------------------

    # Local playlists are plain files of video IDs in the same directory the
    # original frontend uses, so both apps see the same lists.

    'local.playlists' => sub {
        my @lists;
        foreach my $path (sort grep { -f $_ } glob(catfile($local_playlists_dir, '*.txt'))) {
            # The subscription feed's cache is internal plumbing, not a list
            # the user made (the original app lists it; that was a wart).
            next if $path eq $local_subscription_videos_file;
            my $basename = (split m{/}, $path)[-1];
            my $count    = do {
                open my $fh, '<', $path or next;
                my $n = grep { /\S/ } <$fh>;
                close $fh;
                $n;
            };
            push @lists, {
                name  => playlist_display_name($basename),
                file  => $basename,
                count => $count,
                special => ($path eq $watch_history_file  ? 'history'
                        : $path eq $saved_videos_file ? 'saved'
                        : ''),
            };
        }
        return { items => \@lists };
    },

    'local.save_playlist' => sub {
        my ($args) = @_;
        my $playlist_id = $args->{playlist_id};
        die "playlist_id required\n" if not $playlist_id;
        apply_backend_options();

        my $title = $args->{title};
        if (not defined($title) or $title eq '') {
            my $info    = $yv_obj->playlist_from_id($playlist_id, 'snippet');
            my ($first) = @{ $info->{results}{items} // [] };
            $title = $first ? $first->{snippet}{title} : undef;
        }
        die "Could not determine the playlist's title.\n" if not defined($title) or $title eq '';

        # The original's naming: "Title -- PLxx.txt", refused if it exists.
        (my $safe = $title) =~ s{/}{-}g;
        my $basename = "$safe -- $playlist_id.txt";
        my $file     = catfile($local_playlists_dir, $basename);
        die "Playlist <<$title>> is already saved.\n" if -e $file;

        # Walk every page and keep the video IDs, like the original's
        # extract_video_ids_from_playlist.
        local $yv_obj->{maxResults} = 50;
        my (@ids, $token);
        my $prev_token = $PAGE_TOKEN_OVERRIDE;
        eval {
            while (1) {
                $PAGE_TOKEN_OVERRIDE = $token;
                my $out = cards_from_results($yv_obj->videos_from_playlist_id($playlist_id));
                api_error_check($out) if not @ids;
                push @ids, map { $_->{id} } grep { $_->{id} } @{ $out->{items} };
                $token = $out->{next};
                last if not defined($token) or $token eq '' or @ids >= 5000;
            }
            1;
        };
        $PAGE_TOKEN_OVERRIDE = $prev_token;
        die $@ if $@;

        open my $fh, '>', $file or die "Can't write $file: $!\n";
        print {$fh} "$_\n" for @ids;
        close $fh;

        return {
            ok    => \1,
            file  => $basename,
            name  => playlist_display_name($basename),
            count => scalar @ids,
        };
    },

    'local.list' => sub {
        my ($args) = @_;

        my $file = resolve_list_file($args->{name});
        return { items => [] } if not -f $file;

        open my $fh, '<', $file or die "can't read $file: $!\n";
        my (@ids, %seen);
        while (my $line = <$fh>) {
            $line =~ s/\A\s+|\s+\z//g;
            next if $line eq '' or $seen{$line}++;
            unshift @ids, $line;    # newest first
        }
        close $fh;

        @ids = @ids[0 .. ($args->{limit} // 60) - 1] if @ids > ($args->{limit} // 60);
        return { items => [] } if not @ids;

        my $details = eval {
            $yv_obj->video_details(join(',', @ids), 'contentDetails,statistics,snippet');
        };
        return { items => [] } if not defined $details;

        my @cards;
        foreach my $item (@{ $details->{results}{items} // [] }) {
            my $card = card_from_entry($item) or next;
            push @cards, $card;
        }
        return { items => \@cards };
    },

    # Raw video IDs from the watch-history file, no API calls, no page
    # limit: the frontend keeps this as a set to color watched titles,
    # like the original's %WATCHED_VIDEOS loaded at startup.
    'history.ids' => sub {
        return { items => [] } if not -f $watch_history_file;
        open my $fh, '<', $watch_history_file or die "can't read $watch_history_file: $!\n";
        my (%seen, @ids);
        while (my $line = <$fh>) {
            $line =~ s/\A\s+|\s+\z//g;
            push @ids, $line if $line ne '' and not $seen{$line}++;
        }
        close $fh;
        return { items => \@ids };
    },

    # Search keywords -- the original's gtk-history.txt: one per line, oldest
    # first; lines starting with ~ are non-search entries (watched titles).
    'search.history' => sub {
        my $file = $CONFIG{history_file} // catfile($config_dir, 'gtk-history.txt');
        return { items => [] } if not -f $file;

        open my $fh, '<', $file or die "can't read $file: $!\n";
        my (@lines, %seen, @search);
        while (my $line = <$fh>) {
            $line =~ s/\s+\z//;
            next if $line eq '' or substr($line, 0, 1) eq '~';
            push @lines, $line;
        }
        close $fh;

        for my $line (reverse @lines) {    # newest first, keep first sighting
            my $key = fc($line);
            next if $seen{$key}++;
            push @search, $line;
        }

        my $top = $CONFIG{recent_history} // 10;
        @search = @search[0 .. $top - 1] if @search > $top;
        return { items => \@search };
    },

    'search.history.add' => sub {
        my ($args) = @_;
        my $text = $args->{text} // '';
        $text =~ s/\s+/ /g;
        $text =~ s/\A\s+|\s+\z//g;
        return { ok => \0 } if $text eq '';

        # The original also stores watched video titles, prefixed with ~ so
        # they never show up as search keywords (see search.history).
        my $prefix = $args->{title} ? '~' : '';
        return { ok => \0 } if $prefix and substr($text, 0, 1) eq '~';

        my $file = $CONFIG{history_file} // catfile($config_dir, 'gtk-history.txt');
        open my $fh, '>>', $file or die "can't write $file: $!\n";
        print {$fh} $prefix, $text, "\n";
        close $fh;

        # Same trim as the original: at history_limit, keep the recent half.
        my $limit = $CONFIG{history_limit} // 100_000;
        if ($limit > 0 and open my $in, '<', $file) {
            my @all = <$in>;
            close $in;
            if (@all >= $limit) {
                if (open my $out, '>', $file) {
                    print {$out} @all[($limit >> 1) .. $#all];
                    close $out;
                }
            }
        }
        return { ok => \1 };
    },

    # Append a video ID to a list ("history", "saved", or a playlist file
    # name). Duplicates are kept out; the original app just appends, but a
    # duplicate would show the video twice in the grid.
    'local.add' => sub {
        my ($args) = @_;
        my $video_id = $args->{video_id} // '';
        die "no video id\n" if $video_id !~ /\A[-\w]{6,14}\z/;

        my $file = resolve_list_file($args->{name});
        if (-f $file) {
            open my $in, '<', $file or die "can't read $file: $!\n";
            my %have = map { chomp; $_ => 1 } grep { /\S/ } <$in>;
            close $in;
            return { ok => \1 } if $have{$video_id};
        }

        open my $fh, '>>', $file or die "can't write $file: $!\n";
        print {$fh} $video_id, "\n";
        close $fh;
        return { ok => \1 };
    },

    'local.remove' => sub {
        my ($args) = @_;
        my $video_id = $args->{video_id} // '';

        my $file = resolve_list_file($args->{name});
        return { ok => \0 } if not -f $file;

        open my $in, '<', $file or die "can't read $file: $!\n";
        my @lines = grep { my $l = $_; $l =~ s/\s+//g; $l ne '' and $l ne $video_id } <$in>;
        close $in;

        open my $out, '>', $file or die "can't write $file: $!\n";
        print {$out} @lines;
        close $out;
        return { ok => \1 };
    },

    'local.clear' => sub {
        my ($args) = @_;
        my $file = resolve_list_file($args->{name});
        return { ok => \0 } if not -f $file;
        truncate $file, 0 or die "can't clear $file: $!\n";
        return { ok => \1 };
    },

    'local.create' => sub {
        my ($args) = @_;
        my $name = $args->{name} // '';
        $name =~ s/\.txt\z//;
        $name =~ s/[\/\0]/ /g;
        $name =~ s/\A\s+|\s+\z//g;
        die "Pick a name for the playlist.\n" if $name eq '';

        my $basename = "$name.txt";
        my $file     = catfile($local_playlists_dir, $basename);
        die "A playlist called \x{201c}$name\x{201d} already exists.\n" if -e $file;

        open my $fh, '>', $file or die "can't create $file: $!\n";
        close $fh;
        return { ok => \1, file => $basename, name => $name };
    },

    # Delete a local playlist. The history and saved lists cannot be deleted,
    # only cleared.
    'local.delete' => sub {
        my ($args) = @_;
        my $file = resolve_list_file($args->{name});

        die "This list cannot be deleted.\n"
          if $file eq $watch_history_file or $file eq $saved_videos_file;
        die "No such playlist.\n" if not -f $file;

        unlink $file or die "can't delete $file: $!\n";
        return { ok => \1 };
    },

    'history.add' => sub {
        my ($args) = @_;
        # The original records watches under watch_history (default on);
        # save_watched_to_history is a different, off-by-default feature.
        return { ok => \0 } if not($CONFIG{watch_history} // 1);
        return { ok => \0 } if not -d $local_playlists_dir;

        open my $fh, '>>', $watch_history_file or die "can't write $watch_history_file: $!\n";
        print {$fh} ($args->{video_id} // ''), "\n";
        close $fh;

        # Same trim as the original: at the limit, back up and keep the
        # most recent half of the file.
        my $limit = $CONFIG{history_limit} // 100_000;
        if ($limit > 0 and open my $in, '<', $watch_history_file) {
            my @history = grep { /\S/ } <$in>;
            close $in;
            if (@history >= $limit) {
                eval {
                    require File::Copy;
                    File::Copy::cp($watch_history_file, "$watch_history_file.bak");
                };
                if (open my $out, '>', $watch_history_file) {
                    print {$out} join("\n", @history[($limit >> 1) .. $#history]), "\n";
                    close $out;
                }
            }
        }
        return { ok => \1 };
    },
);

# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

binmode(STDIN,  ':encoding(UTF-8)');
binmode(STDOUT, ':encoding(UTF-8)');
STDOUT->autoflush(1);

require JSON::PP;
my $json = JSON::PP->new->utf8(0)->allow_nonref;

sub reply {
    my ($id, $ok, $payload) = @_;
    my $msg = { id => $id, ok => $ok };
    if ($ok) {
        $msg->{result} = $payload;
    }
    else {
        $msg->{error} = "$payload";
        chomp $msg->{error};
    }
    print STDOUT $json->encode($msg), "\n";
}

while (my $line = <STDIN>) {
    $line =~ s/\A\s+|\s+\z//g;
    next if $line eq '';

    my $req = eval { $json->decode($line) };
    if (not ref $req) {
        reply(undef, 0, "malformed request: $@");
        next;
    }

    my ($id, $method) = @{$req}{qw(id method)};
    my $handler = $METHODS{$method // ''};

    if (not $handler) {
        reply($id, 0, "unknown method: " . ($method // '<none>'));
        next;
    }

    warn "[req] $method\n" if $VERBOSE;

    $LAST_API_ERROR     = undef;
    $PAGE_TOKEN_OVERRIDE = ($req->{args} // {})->{page_token};
    my $result = eval { $handler->($req->{args} // {}) };
    if ($@) {
        warn "[err] $method: $@" if $@;
        reply($id, 0, $@ // 'unknown error');
        next;
    }

    reply($id, 1, $result);
}

exit 0;
