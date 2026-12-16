window.Components = window.Components || {};

// Retries a failed avatar download (CDN hiccup) a few times with a
// cache-busting param, rather than leaving a blank circle until restart.
const AVATAR_IMAGE_RETRY_DELAYS_MS = [3000, 10000, 30000];

function FavoriteAvatarImage({ url }) {
  const [attempt, setAttempt] = React.useState(0);
  const timerRef = React.useRef(null);

  React.useEffect(() => {
    setAttempt(0);
  }, [url]);

  React.useEffect(() => () => window.clearTimeout(timerRef.current), []);

  const handleError = () => {
    if (attempt >= AVATAR_IMAGE_RETRY_DELAYS_MS.length) return;
    timerRef.current = window.setTimeout(
      () => setAttempt((value) => value + 1),
      AVATAR_IMAGE_RETRY_DELAYS_MS[attempt]
    );
  };

  const src = attempt === 0 ? url : `${url}${url.includes("?") ? "&" : "?"}retry=${attempt}`;
  return <img src={src} alt="" loading="lazy" onError={handleError} />;
}

window.Components.FavoritesRail = function FavoritesRail({
  favorites,
  selectedChannel,
  open,
  onToggle,
  onSelect,
  onAdd,
  onRemove,
  onPin,
  onRefresh,
  liveFx = {},
  onAcknowledgeLive,
}) {
  const Icon = window.Components.Icon;

  return (
    <aside className={`rail left ${open ? "" : "collapsed"}`}>
      <div className="rail-head">
        <span className="rail-title">Favorites</span>
        <div className="rail-actions">
          <button className="icon-btn" title="Add favorite" onClick={onAdd}>
            <Icon name="plus" />
          </button>
          {open && (
            <button className="icon-btn" title="Refresh favorites" onClick={onRefresh}>
              <Icon name="refresh" />
            </button>
          )}
          <button
            className="icon-btn rail-toggle"
            title={open ? "Collapse favorites" : "Expand favorites"}
            onClick={() => onToggle(!open)}
          >
            <Icon name="chevron" />
          </button>
        </div>
      </div>
      <div className="favorites-list">
        {favorites.length === 0 && <div className="empty-state">No favorites yet</div>}
        {favorites.map((favorite) => {
          const channel = favorite.channel_name;
          const selected = channel === selectedChannel;
          const fx = favorite.is_live ? liveFx[channel] : null;
          return (
            <button
              key={channel}
              className={`favorite-row ${selected ? "selected" : ""} ${favorite.is_pinned ? "pinned" : ""}`}
              onClick={() => {
                onAcknowledgeLive?.(channel);
                onSelect(channel);
              }}
              onDoubleClick={() => onSelect(channel, true)}
            >
              <span
                className={`avatar ${favorite.is_live ? "live" : ""} ${fx ? `just-live fx-${fx.style}` : ""} ${favorite.profile_image_url ? "has-image" : ""}`}
                style={fx ? { animationDelay: fx.delay, animationDuration: fx.duration } : undefined}
                title={open ? undefined : channel}
              >
                {favorite.profile_image_url && (
                  <FavoriteAvatarImage url={favorite.profile_image_url} />
                )}
              </span>
              <span className="fav-name" title={channel}>{channel}</span>
              <span className="rail-actions">
                <span
                  className="icon-btn pin"
                  title={favorite.is_pinned ? "Unpin" : "Pin"}
                  onClick={(event) => {
                    event.stopPropagation();
                    onPin(channel);
                  }}
                >
                  <Icon name="pin" />
                </span>
                {selected && (
                  <span
                    className="icon-btn"
                    title="Remove"
                    onClick={(event) => {
                      event.stopPropagation();
                      onRemove(channel);
                    }}
                  >
                    <Icon name="trash" />
                  </span>
                )}
              </span>
            </button>
          );
        })}
      </div>
    </aside>
  );
};
