use std::{io, ptr};

use raw_window_handle::{HasWindowHandle, RawWindowHandle};
use windows_sys::Win32::{
    Foundation::HINSTANCE,
    System::LibraryLoader::GetModuleHandleW,
    UI::WindowsAndMessaging::{
        DestroyIcon, GetSystemMetrics, HICON, ICON_BIG, ICON_SMALL, IMAGE_ICON, LoadImageW,
        SM_CXICON, SM_CXSMICON, SM_CYICON, SM_CYSMICON, SendMessageW, WM_SETICON,
    },
};

// The icon group embedded by app.rc.
const APP_ICON_RESOURCE: u16 = 1;

pub(crate) struct WindowIcons {
    small: Icon,
    large: Icon,
}

impl WindowIcons {
    pub(crate) fn load() -> io::Result<Self> {
        // SAFETY: A null name requests the current executable's module handle.
        let module = unsafe { GetModuleHandleW(ptr::null()) };
        if module.is_null() {
            return Err(io::Error::last_os_error());
        }
        Ok(Self {
            small: Icon::load(module, SM_CXSMICON, SM_CYSMICON)?,
            large: Icon::load(module, SM_CXICON, SM_CYICON)?,
        })
    }

    pub(crate) fn set(&self, context: &eframe::CreationContext<'_>) -> io::Result<()> {
        let handle = context.window_handle().map_err(io::Error::other)?;
        let RawWindowHandle::Win32(window) = handle.as_raw() else {
            return Err(io::Error::other("expected a Win32 window handle"));
        };
        let hwnd = window.hwnd.get() as _;
        // SAFETY: The creation context supplies a live HWND, and main holds both icons
        // until eframe returns and destroys the window.
        unsafe {
            SendMessageW(hwnd, WM_SETICON, ICON_BIG as usize, self.large.0 as isize);
            SendMessageW(hwnd, WM_SETICON, ICON_SMALL as usize, self.small.0 as isize);
        }
        Ok(())
    }
}

struct Icon(HICON);

impl Icon {
    fn load(module: HINSTANCE, width_metric: i32, height_metric: i32) -> io::Result<Self> {
        // SAFETY: LoadImageW accepts an integer resource ID encoded as a pointer.
        // With no LR_SHARED flag the resulting handle is owned by this Icon.
        let icon = unsafe {
            LoadImageW(
                module,
                APP_ICON_RESOURCE as usize as *const u16,
                IMAGE_ICON,
                GetSystemMetrics(width_metric),
                GetSystemMetrics(height_metric),
                0,
            )
        };
        if icon.is_null() {
            return Err(io::Error::last_os_error());
        }
        Ok(Self(icon))
    }
}

impl Drop for Icon {
    fn drop(&mut self) {
        // SAFETY: This is the owned, non-shared handle returned by LoadImageW.
        unsafe { DestroyIcon(self.0) };
    }
}
