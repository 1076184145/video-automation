/** Give a job's preview video the browser's own playback controls. */
export function restoreNativeVideoControls(video) {
  video.setAttribute("controls", "");
}
