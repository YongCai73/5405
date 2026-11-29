using System.Windows;
using System.Windows.Controls;

namespace MeetingCopilot.Windows;

/// <summary>A styled, per-import choice made after the user picks an audio file.</summary>
public partial class SpeakerCountDialog : Window
{
    public SpeakerCountDialog()
    {
        InitializeComponent();
        CountBox.SelectedIndex = 0;
        UpdateHint();
    }

    public static int? Pick(Window owner)
    {
        var dialog = new SpeakerCountDialog { Owner = owner };
        return dialog.ShowDialog() == true && dialog.CountBox.SelectedItem is ComboBoxItem item
            && int.TryParse(item.Tag?.ToString(), out var count) ? count : null;
    }

    private void CountBox_SelectionChanged(object sender, SelectionChangedEventArgs e) => UpdateHint();

    private void UpdateHint()
    {
        HintText.Text = CountBox.SelectedIndex == 0
            ? "The app will estimate the count locally. If the result is unreliable, it keeps your transcript but omits speaker labels."
            : "Known counts produce more reliable anonymous labels. The app will show Speaker 1, Speaker 2, and so on—never guessed names.";
    }

    private void Cancel_Click(object sender, RoutedEventArgs e) => DialogResult = false;
    private void Start_Click(object sender, RoutedEventArgs e) => DialogResult = true;
}
