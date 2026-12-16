module.exports = {
    entry: {
        ConditionalBlockDisplay: [
            './xmodule/js/src/xmodule.js',
            './xmodule/js/src/conditional/display.js',
            './xmodule/js/src/javascript_loader.js',
            './xmodule/js/src/collapsible.js'
        ],
        ConditionalBlockEditor: [
            './xmodule/js/src/xmodule.js',
            './xmodule/js/src/sequence/edit.js'
        ],
        CustomTagBlockDisplay: './xmodule/js/src/xmodule.js',
        CustomTagBlockEditor: [
            './xmodule/js/src/xmodule.js',
            './xmodule/js/src/raw/edit/xml.js'
        ],
        HtmlBlockEditor: [
            './xmodule/js/src/xmodule.js',
            './xmodule/js/src/html/edit.js'
        ],
        LibraryContentBlockEditor: [
            './xmodule/js/src/xmodule.js',
            './xmodule/js/src/vertical/edit.js'
        ],
        SequenceBlockDisplay: [
            './xmodule/js/src/xmodule.js',
            './xmodule/js/src/sequence/display.js'
        ],
        SequenceBlockEditor: './xmodule/js/src/xmodule.js',
        SplitTestBlockDisplay: './xmodule/js/src/xmodule.js',
        SplitTestBlockEditor: [
            './xmodule/js/src/xmodule.js',
            './xmodule/js/src/sequence/edit.js'
        ]
    }
};
