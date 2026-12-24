package us.fatykhov.nous.companion.ui.catalog

import android.content.ClipData
import android.content.ClipboardManager
import android.os.Build
import androidx.compose.foundation.background
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.selection.DisableSelection
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.Block
import us.fatykhov.nous.companion.ui.ButtonKind
import us.fatykhov.nous.companion.ui.Dimens
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.NousButton
import us.fatykhov.nous.companion.ui.NousType

/** What Nous put into a fence, on the panel of a code block, with "Copy" above it, which waits until it is [whole]. A text has the letters of the reply, code its own and the name of its language. */
@Composable
internal fun ReplyFence(block: Block.CodeBlock, words: TextStyle, whole: Boolean) {
    val t = LocalNousTheme.current
    Column(Modifier.fillMaxWidth().background(t.surfaceHover, RoundedCornerShape(Dimens.tile))) {
        DisableSelection {
            Row(Modifier.fillMaxWidth().padding(start = 12.dp), verticalAlignment = Alignment.CenterVertically) {
                Text(block.lang.orEmpty().takeUnless { block.isText }.orEmpty(), Modifier.weight(1f), style = NousType.small, color = t.muted)
                Copy(if (block.isText) "Copy this text" else "Copy this code", whole) { block.value }
            }
        }
        Text(
            block.value, (if (block.aligned) Modifier.horizontalScroll(rememberScrollState()) else Modifier).padding(start = 12.dp, end = 12.dp, bottom = 12.dp),
            softWrap = !block.aligned, style = if (block.isText) words else NousType.small.copy(fontFamily = t.mono, color = t.text),
        )
    }
}

/** [spoken] says what is copied: there can be several. */
@Composable
internal fun Copy(spoken: String, whole: Boolean, modifier: Modifier = Modifier, words: () -> String) {
    val context = LocalContext.current
    var copied by remember { mutableStateOf(0) }   // counts, so that another press begins the two seconds anew
    LaunchedEffect(copied) { if (copied > 0) { delay(2_000); copied = 0 } }
    NousButton(
        onClick = {
            context.getSystemService(ClipboardManager::class.java).setPrimaryClip(ClipData.newPlainText("Nous", words()))
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) copied++   // from Android 13 on the system says it
        },
        modifier, enabled = whole, kind = ButtonKind.Borderless, contentPadding = PaddingValues(12.dp),
    ) {
        Box(contentAlignment = Alignment.CenterEnd) {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) Text("Copied", Modifier.alpha(0f).clearAndSetSemantics { })   // keeps its room, so that nothing beside it moves
            if (copied > 0) Text("Copied", Modifier.semantics { liveRegion = LiveRegionMode.Polite })
            else Text("Copy", Modifier.semantics { contentDescription = spoken })
        }
    }
}
